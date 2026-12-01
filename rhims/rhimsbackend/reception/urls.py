from django.urls import path
from pharmacist.payment_views import DepositListView, DepositView, ReceiptView
from reception.change_due_views import AdjustView, CashReportView, LookupView, PendingListView, ReturnView, WriteOffView
from pharmacist.stay_bill_views import BillDocumentView, StayAccountView, StayListView
from .views import (
    CreatePatientView,
    PatientListView,
    PatientDetailView,
    RevisitCheckView,
    CreateConsultationBillView,
    ConsultationBillListView,
    ConsultationBillDetailView,
    MarkBillPaidView,
    PatientConsultationHistoryView,
    ActiveDoctorsForReceptionView,
    ReassignBillDoctorView,
    CancelBillView,
    ConsultationPreBookingListCreateView,
    ConsultationPreBookingDetailView,
    ConsultationPreBookingPayView,
    ConsultationPreBookingConvertView,
    ConsultationPreBookingCancelView,
    ReceptionPharmacyBillListView,
    ReceptionPharmacyBillDetailView,
)

urlpatterns = [
    # ── Patients ─────────────────────────────────────────────────
    path('patients/create/', CreatePatientView.as_view(),        name='patient-create'),
    path('patients/',        PatientListView.as_view(),          name='patient-list'),
    path('patients/<int:pk>/', PatientDetailView.as_view(),      name='patient-detail'),

    # ── Revisit check ─────────────────────────────────────────────
    path('revisit-check/', RevisitCheckView.as_view(),           name='revisit-check'),

    # ── Active doctors dropdown (for bill creation) ──────────────
    path('active-doctors/', ActiveDoctorsForReceptionView.as_view(), name='active-doctors'),

    # ── Consultation bills ───────────────────────────────────────
    path('bills/create/',        CreateConsultationBillView.as_view(), name='bill-create'),
    path('bills/',               ConsultationBillListView.as_view(),   name='bill-list'),
    path('bills/<int:pk>/',      ConsultationBillDetailView.as_view(), name='bill-detail'),
    path('bills/<int:pk>/pay/',  MarkBillPaidView.as_view(),           name='bill-pay'),
    path('bills/<int:pk>/cancel/', CancelBillView.as_view(),           name='bill-cancel'),
    path('bills/<int:pk>/reassign-doctor/', ReassignBillDoctorView.as_view(), name='bill-reassign-doctor'),

    # ── Pharmacy bills sent to reception ───────────────────────────
    # Stage 6A (D30): READ-ONLY view/print of stay bills (reception does not collect against them)
    path('stay-bills/stays/', StayListView.as_view(), name='reception-stay-bill-stays'),
    path('stay-bills/stays/<int:consultation_id>/', StayAccountView.as_view(), name='reception-stay-bill-account'),
    path('change-due/pending/', PendingListView.as_view(), name='change-due-pending'),
    path('change-due/lookup/', LookupView.as_view(), name='change-due-lookup'),
    path('change-due/cash-report/', CashReportView.as_view(), name='change-due-cash-report'),
    path('change-due/<int:pk>/return/', ReturnView.as_view(), name='change-due-return'),
    path('change-due/<int:pk>/adjust/', AdjustView.as_view(), name='change-due-adjust'),
    path('change-due/<int:pk>/write-off/', WriteOffView.as_view(), name='change-due-write-off'),
    path('deposits/', DepositView.as_view(), name='reception-deposit'),
    path('deposits/<int:consultation_id>/', DepositListView.as_view(), name='reception-deposit-list'),
    path('deposits/receipt/<int:payment_id>/', ReceiptView.as_view(), name='reception-deposit-receipt'),
    path('stay-bills/<int:bill_id>/document/', BillDocumentView.as_view(), name='reception-stay-bill-document'),
    path('pharmacy-bills/',         ReceptionPharmacyBillListView.as_view(),   name='reception-pharmacy-bill-list'),
    path('pharmacy-bills/<int:pk>/', ReceptionPharmacyBillDetailView.as_view(), name='reception-pharmacy-bill-detail'),


    # ── Patient consultation history ─────────────────────────────
    path('patients/<int:patient_id>/history/', PatientConsultationHistoryView.as_view(), name='patient-history'),

    # ── Consultation prebookings ───────────────────────────────────
    path('prebookings/',                ConsultationPreBookingListCreateView.as_view(), name='prebooking-list-create'),
    path('prebookings/<int:pk>/',       ConsultationPreBookingDetailView.as_view(),     name='prebooking-detail'),
    path('prebookings/<int:pk>/pay/',   ConsultationPreBookingPayView.as_view(),        name='prebooking-pay'),
    path('prebookings/<int:pk>/convert/', ConsultationPreBookingConvertView.as_view(),  name='prebooking-convert'),
    path('prebookings/<int:pk>/cancel/', ConsultationPreBookingCancelView.as_view(),    name='prebooking-cancel'),
]