from rest_framework import generics, permissions, status, filters
from rest_framework.views import APIView
from rest_framework.response import Response
from django.utils import timezone
from django.db.models import Q
from django_filters.rest_framework import DjangoFilterBackend

from accounts.models import User
from .models import Complaint, ComplaintStatusHistory, Notification
from .serializers import (
    ComplaintListSerializer, ComplaintDetailSerializer, ComplaintCreateSerializer,
    ComplaintAssignSerializer, ComplaintStatusUpdateSerializer, ComplaintEscalateSerializer,
    ComplaintReassignSerializer, ComplaintResolveSerializer, NotificationSerializer
)
from . import sms_service


def log_history(complaint, changed_by, old_status, new_status, old_officer=None, new_officer=None, note=""):
    ComplaintStatusHistory.objects.create(
        complaint=complaint,
        changed_by=changed_by,
        old_status=old_status,
        new_status=new_status,
        old_officer=old_officer,
        new_officer=new_officer,
        note=note,
    )


class IsPoliceStaff(permissions.BasePermission):
    def has_permission(self, request, view):
        return request.user.is_authenticated and request.user.is_police_staff


class IsOperatorOrAbove(permissions.BasePermission):
    def has_permission(self, request, view):
        return request.user.is_authenticated and request.user.role in [
            User.Role.OPERATOR, User.Role.SENIOR_OFFICER, User.Role.SUPER_ADMIN
        ]


class IsSeniorOrAdmin(permissions.BasePermission):
    def has_permission(self, request, view):
        return request.user.is_authenticated and request.user.role in [
            User.Role.SENIOR_OFFICER, User.Role.SUPER_ADMIN
        ]


class ComplaintListCreateView(generics.ListCreateAPIView):
    filter_backends = [DjangoFilterBackend, filters.SearchFilter, filters.OrderingFilter]
    filterset_fields = ['status', 'priority', 'category', 'assigned_officer']
    search_fields = ['complaint_number', 'title', 'complainant_name', 'complainant_phone']
    ordering_fields = ['created_at', 'deadline', 'priority']

    def get_serializer_class(self):
        if self.request.method == 'POST':
            return ComplaintCreateSerializer
        return ComplaintListSerializer

    def get_permissions(self):
        if self.request.method == 'POST':
            return [IsOperatorOrAbove()]
        return [permissions.IsAuthenticated()]

    def get_queryset(self):
        user = self.request.user
        if user.role == User.Role.CITIZEN:
            return Complaint.objects.filter(citizen=user)
        elif user.role == User.Role.POLICE_OFFICER:
            return Complaint.objects.filter(assigned_officer=user)
        elif user.role == User.Role.OPERATOR:
            return Complaint.objects.all()
        else:  # senior, admin
            return Complaint.objects.all()

    def perform_create(self, serializer):
        user = self.request.user
        complaint = serializer.save(
            submitted_by=user,
            citizen=user if user.role == User.Role.CITIZEN else None,
            status=Complaint.Status.PENDING,
        )
        log_history(complaint, user, '', Complaint.Status.PENDING, note="Complaint registered")
        sms_service.notify_complaint_registered(complaint)


class ComplaintDetailView(generics.RetrieveAPIView):
    serializer_class = ComplaintDetailSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        user = self.request.user
        if user.role == User.Role.CITIZEN:
            return Complaint.objects.filter(citizen=user)
        return Complaint.objects.all()


class ComplaintTrackView(APIView):
    """Public tracking by complaint number + phone number."""
    permission_classes = [permissions.AllowAny]

    def get(self, request):
        complaint_number = request.query_params.get('complaint_number')
        phone = request.query_params.get('phone')

        if not complaint_number or not phone:
            return Response(
                {'error': 'complaint_number and phone are required'},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            complaint = Complaint.objects.get(
                complaint_number=complaint_number,
                complainant_phone=phone
            )
            serializer = ComplaintDetailSerializer(complaint)
            return Response(serializer.data)
        except Complaint.DoesNotExist:
            return Response({'error': 'Complaint not found'}, status=status.HTTP_404_NOT_FOUND)

class AssignComplaintView(APIView):
    """Operator assigns officer, priority, deadline."""
    permission_classes = [IsOperatorOrAbove]

    def post(self, request, pk):
        try:
            complaint = Complaint.objects.get(pk=pk)
        except Complaint.DoesNotExist:
            return Response({'error': 'Not found'}, status=status.HTTP_404_NOT_FOUND)

        serializer = ComplaintAssignSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data
        try:
            officer = User.objects.get(pk=data['assigned_officer'], role=User.Role.POLICE_OFFICER)
        except User.DoesNotExist:
            return Response({'error': 'Officer not found'}, status=status.HTTP_404_NOT_FOUND)

        old_status = complaint.status
        old_officer = complaint.assigned_officer

        complaint.assigned_officer = officer
        complaint.priority = data['priority']
        complaint.deadline = data['deadline']
        complaint.status = Complaint.Status.ASSIGNED
        complaint.save()

        log_history(
            complaint, request.user, old_status, Complaint.Status.ASSIGNED,
            old_officer=old_officer, new_officer=officer,
            note=data.get('note', '') or f"Assigned to {officer.full_name} with {data['priority']} priority. Deadline: {data['deadline']}"
        )
        sms_service.notify_complaint_assigned(complaint)

        return Response({
            'message': 'Complaint assigned successfully',
            'complaint_number': complaint.complaint_number
        })



class UpdateStatusView(APIView):
    """Officer updates complaint status."""
    permission_classes = [IsPoliceStaff]

    def post(self, request, pk):
        try:
            complaint = Complaint.objects.get(pk=pk)
        except Complaint.DoesNotExist:
            return Response({'error': 'Not found'}, status=status.HTTP_404_NOT_FOUND)

        # Officers can only update their own assigned complaints
        user = request.user
        if user.role == User.Role.POLICE_OFFICER and complaint.assigned_officer != user:
            return Response({'error': 'Not your assigned complaint'}, status=status.HTTP_403_FORBIDDEN)

        serializer = ComplaintStatusUpdateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        old_status = complaint.status
        new_status = serializer.validated_data['status']
        note = serializer.validated_data.get('note', '')

        complaint.status = new_status
        if new_status == Complaint.Status.RESOLVED:
            complaint.resolved_at = timezone.now()
        complaint.save()

        log_history(complaint, request.user, old_status, new_status, note=note)

        if new_status == Complaint.Status.RESOLVED:
            sms_service.notify_complaint_resolved(complaint)
        else:
            sms_service.notify_status_update(complaint, note)

        return Response({'message': f'Status updated to {new_status}'})

class EscalateComplaintView(APIView):
    """Manually escalate complaint to senior officer."""
    permission_classes = [IsOperatorOrAbove]

    def post(self, request, pk):
        try:
            complaint = Complaint.objects.get(pk=pk)
        except Complaint.DoesNotExist:
            return Response({'error': 'Not found'}, status=status.HTTP_404_NOT_FOUND)

        if complaint.status in [Complaint.Status.RESOLVED, Complaint.Status.CLOSED]:
            return Response(
                {'error': 'Cannot escalate a resolved or closed complaint'},
                status=status.HTTP_400_BAD_REQUEST
            )

        serializer = ComplaintEscalateSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data
        try:
            senior = User.objects.get(pk=data['escalated_to'], role=User.Role.SENIOR_OFFICER)
        except User.DoesNotExist:
            return Response({'error': 'Senior officer not found'}, status=status.HTTP_404_NOT_FOUND)

        old_status = complaint.status
        complaint.escalated_to = senior
        complaint.escalation_reason = data['reason']
        complaint.escalated_at = timezone.now()
        complaint.status = Complaint.Status.ESCALATED
        complaint.save()

        log_history(
            complaint, request.user, old_status, Complaint.Status.ESCALATED,
            note=f"Manually escalated to Senior Officer {senior.full_name}. Reason: {data['reason']}"
        )
        sms_service.notify_escalated(complaint)

        return Response({'message': 'Complaint escalated successfully'})

class ReassignComplaintView(APIView):
    """Senior officer reassigns after escalation."""
    permission_classes = [IsSeniorOrAdmin]

    def post(self, request, pk):
        try:
            complaint = Complaint.objects.get(pk=pk)
        except Complaint.DoesNotExist:
            return Response({'error': 'Not found'}, status=status.HTTP_404_NOT_FOUND)

        serializer = ComplaintReassignSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        data = serializer.validated_data
        try:
            officer = User.objects.get(pk=data['assigned_officer'], role=User.Role.POLICE_OFFICER)
        except User.DoesNotExist:
            return Response({'error': 'Officer not found'}, status=status.HTTP_404_NOT_FOUND)

        old_status = complaint.status
        old_officer = complaint.assigned_officer

        complaint.assigned_officer = officer
        complaint.priority = data['priority']
        complaint.deadline = data['deadline']
        complaint.status = Complaint.Status.ASSIGNED
        complaint.save()

        log_history(
            complaint, request.user, old_status, Complaint.Status.ASSIGNED,
            old_officer=old_officer, new_officer=officer,
            note=data.get('note', f"Reassigned by Senior Officer to {officer.full_name}")
        )
        sms_service.notify_complaint_assigned(complaint)

        return Response({'message': 'Complaint reassigned successfully'})


class DashboardStatsView(APIView):
    """Dashboard statistics for admin/senior officer."""
    permission_classes = [IsPoliceStaff]

    def get(self, request):
        user = request.user

        if user.role == User.Role.POLICE_OFFICER:
            base_qs = Complaint.objects.filter(assigned_officer=user)
        else:
            base_qs = Complaint.objects.all()

        today = timezone.now().date()
        stats = {
            'total': base_qs.count(),
            'pending': base_qs.filter(status=Complaint.Status.PENDING).count(),
            'assigned': base_qs.filter(status=Complaint.Status.ASSIGNED).count(),
            'in_progress': base_qs.filter(status=Complaint.Status.IN_PROGRESS).count(),
            'escalated': base_qs.filter(status=Complaint.Status.ESCALATED).count(),
            'resolved': base_qs.filter(status=Complaint.Status.RESOLVED).count(),
            'overdue': base_qs.filter(
                deadline__lt=today
            ).exclude(status__in=[Complaint.Status.RESOLVED, Complaint.Status.CLOSED]).count(),
            'by_category': {},
            'by_priority': {},
        }

        for cat in Complaint.Category:
            stats['by_category'][cat.value] = base_qs.filter(category=cat).count()

        for pri in Complaint.Priority:
            stats['by_priority'][pri.value] = base_qs.filter(priority=pri).count()

        return Response(stats)
    

class AnalyticsView(APIView):
    """Detailed analytics for admin and senior officer only."""
    permission_classes = [IsSeniorOrAdmin]

    def get(self, request):
        from django.db.models import Count, Avg, F, ExpressionWrapper, DurationField
        from django.db.models.functions import TruncMonth
        import datetime

        # Date range filter
        date_from = request.query_params.get('date_from')
        date_to = request.query_params.get('date_to')

        base_qs = Complaint.objects.all()

        if date_from:
            try:
                base_qs = base_qs.filter(
                    created_at__date__gte=datetime.date.fromisoformat(date_from)
                )
            except ValueError:
                pass

        if date_to:
            try:
                base_qs = base_qs.filter(
                    created_at__date__lte=datetime.date.fromisoformat(date_to)
                )
            except ValueError:
                pass

        total = base_qs.count()
        resolved = base_qs.filter(status=Complaint.Status.RESOLVED).count()
        escalated = base_qs.filter(status=Complaint.Status.ESCALATED).count()

        # ── Resolution Rate ──────────────────────────
        resolution_rate = round((resolved / total * 100), 1) if total > 0 else 0

        # ── Escalation Rate ──────────────────────────
        escalation_rate = round((escalated / total * 100), 1) if total > 0 else 0

        # ── Average Days to Resolve ──────────────────
        resolved_qs = base_qs.filter(
            status=Complaint.Status.RESOLVED,
            resolved_at__isnull=False
        )
        avg_days = 0
        if resolved_qs.exists():
            total_days = 0
            count = 0
            for c in resolved_qs:
                if c.resolved_at and c.created_at:
                    delta = c.resolved_at - c.created_at
                    total_days += delta.days
                    count += 1
            avg_days = round(total_days / count, 1) if count > 0 else 0

        # ── Monthly Trend ────────────────────────────
        monthly_data = (
            base_qs
            .annotate(month=TruncMonth('created_at'))
            .values('month')
            .annotate(total=Count('id'))
            .order_by('month')
        )
        monthly_trend = [
            {
                'month': item['month'].strftime('%b %Y'),
                'total': item['total'],
            }
            for item in monthly_data
            if item['month'] is not None
        ]

        # ── Category Breakdown ───────────────────────
        category_data = {}
        for cat in Complaint.Category:
            cat_qs = base_qs.filter(category=cat)
            cat_total = cat_qs.count()
            cat_resolved = cat_qs.filter(status=Complaint.Status.RESOLVED).count()
            if cat_total > 0:
                category_data[cat.value] = {
                    'label': cat.label,
                    'total': cat_total,
                    'resolved': cat_resolved,
                    'pending': cat_qs.filter(
                        status__in=[
                            Complaint.Status.PENDING,
                            Complaint.Status.ASSIGNED,
                            Complaint.Status.IN_PROGRESS
                        ]
                    ).count(),
                    'escalated': cat_qs.filter(
                        status=Complaint.Status.ESCALATED
                    ).count(),
                    'resolution_rate': round(cat_resolved / cat_total * 100, 1),
                }

        # ── Officer Performance ──────────────────────
        officers = User.objects.filter(
            role=User.Role.POLICE_OFFICER,
            is_active=True
        )
        officer_performance = []
        for officer in officers:
            officer_qs = base_qs.filter(assigned_officer=officer)
            o_total = officer_qs.count()
            if o_total > 0:
                o_resolved = officer_qs.filter(
                    status=Complaint.Status.RESOLVED
                ).count()
                o_escalated = officer_qs.filter(
                    status=Complaint.Status.ESCALATED
                ).count()
                o_pending = officer_qs.filter(
                    status__in=[
                        Complaint.Status.PENDING,
                        Complaint.Status.ASSIGNED,
                        Complaint.Status.IN_PROGRESS
                    ]
                ).count()

                # Average days to resolve for this officer
                o_resolved_qs = officer_qs.filter(
                    status=Complaint.Status.RESOLVED,
                    resolved_at__isnull=False
                )
                o_avg_days = 0
                if o_resolved_qs.exists():
                    total_d = sum(
                        (c.resolved_at - c.created_at).days
                        for c in o_resolved_qs
                        if c.resolved_at and c.created_at
                    )
                    o_avg_days = round(total_d / o_resolved_qs.count(), 1)

                officer_performance.append({
                    'id': officer.id,
                    'name': officer.full_name,
                    'badge_number': officer.badge_number or '—',
                    'station': officer.station or '—',
                    'total': o_total,
                    'resolved': o_resolved,
                    'escalated': o_escalated,
                    'pending': o_pending,
                    'resolution_rate': round(o_resolved / o_total * 100, 1),
                    'avg_days_to_resolve': o_avg_days,
                })

        # Sort officers by resolution rate descending
        officer_performance.sort(
            key=lambda x: x['resolution_rate'],
            reverse=True
        )

        return Response({
            'summary': {
                'total': total,
                'resolved': resolved,
                'escalated': escalated,
                'resolution_rate': resolution_rate,
                'escalation_rate': escalation_rate,
                'avg_days_to_resolve': avg_days,
            },
            'monthly_trend': monthly_trend,
            'category_breakdown': category_data,
            'officer_performance': officer_performance,
        })