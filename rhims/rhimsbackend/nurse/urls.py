from django.urls import path

from clinical import charge_views, views as clinical_views

from .views import NursePatientsView

urlpatterns = [
    path("patients/", NursePatientsView.as_view(), name="nurse-patients"),
    # Stage 2 — tasks and charting (views live in the clinical app)
    path("patients/<int:consultation_id>/chart/", clinical_views.ConsultationChartView.as_view(), name="nurse-chart"),
    path("patients/<int:consultation_id>/vitals-trend/", clinical_views.ConsultationVitalsTrendView.as_view(), name="nurse-vitals-trend"),
    path("tasks/", clinical_views.NurseTaskListView.as_view(), name="nurse-tasks"),
    path("tasks/<int:task_id>/complete/", clinical_views.NurseTaskCompleteView.as_view(), name="nurse-task-complete"),
    path("completions/<int:completion_id>/undo/", clinical_views.NurseCompletionUndoView.as_view(), name="nurse-completion-undo"),
    path("orders/<int:order_id>/give-prn/", clinical_views.NurseGivePRNView.as_view(), name="nurse-give-prn"),
    path("orders/procedure/", clinical_views.NurseProcedureView.as_view(), name="nurse-add-procedure"),
    path("vitals/", clinical_views.VitalsView.as_view(), name="nurse-vitals"),
    path("notes/", clinical_views.NotesView.as_view(), name="nurse-notes"),
    path("medicines/", clinical_views.MedicineListView.as_view(), name="nurse-medicines"),
    path("procedures/", clinical_views.ProcedureCatalogView.as_view(), name="nurse-procedures"),
    path("alerts/", clinical_views.AlertsView.as_view(), name="nurse-alerts"),
    path("supplies/", clinical_views.SupplyListView.as_view(), name="nurse-supplies"),
    path("shortages/raise/", clinical_views.ShortageRaiseView.as_view(), name="nurse-shortage-raise"),
    path("allergies/", clinical_views.AllergyListCreateView.as_view(), name="nurse-allergies"),
    path("allergy-check/", clinical_views.AllergyCheckView.as_view(), name="nurse-allergy-check"),
    # Stage 4 — supplies used on a patient, opened bottles/tubes
    path("medicines/<int:medicine_id>/batches/", clinical_views.MedicineBatchListView.as_view(), name="nurse-medicine-batches"),
    path("supplies/use/", clinical_views.NurseSupplyUseView.as_view(), name="nurse-supply-use"),
    path("containers/", clinical_views.NurseContainerListView.as_view(), name="nurse-containers"),
    path("containers/<int:container_id>/finish/", clinical_views.NurseContainerFinishView.as_view(), name="nurse-container-finish"),
    path("backdate-requests/", clinical_views.NurseBackdateRequestView.as_view(), name="nurse-backdate"),
    # Stage 5B — doctor visits and nursing services (no prices in any nurse response)
    path("service-charges/doctors/", charge_views.NurseDoctorChoicesView.as_view(), name="nurse-visit-doctors"),
    path("service-charges/services/", charge_views.NurseServiceChoicesView.as_view(), name="nurse-nursing-services"),
    path("doctor-visits/", charge_views.DoctorVisitCreateView.as_view(), name="nurse-doctor-visit"),
    path("nursing-services/", charge_views.NursingServiceCreateView.as_view(), name="nurse-nursing-service-add"),
    path("service-charges/nursing/<int:entry_id>/confirm/", charge_views.DailyLineConfirmView.as_view(), name="nurse-daily-confirm"),
    path("service-charges/nursing/<int:entry_id>/adjust/", charge_views.DailyLineAdjustView.as_view(), name="nurse-daily-adjust"),
    path("service-charges/<str:kind>/<int:entry_id>/void/", charge_views.ServiceChargeVoidView.as_view(), name="nurse-service-charge-void"),
    path("stays/<int:stay_id>/service-charges/", charge_views.StayServiceChargesView.as_view(), name="nurse-stay-service-charges"),
]
