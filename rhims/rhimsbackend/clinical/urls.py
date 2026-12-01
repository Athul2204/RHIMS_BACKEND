from django.urls import path

from . import charge_views, discharge_views, instruction_views, views

urlpatterns = [
    # Task 5 — manual nursing instructions
    path('stays/<int:stay_id>/instructions/', instruction_views.StayInstructionsView.as_view(), name='clinical-stay-instructions'),
    path('instructions/<int:instruction_id>/', instruction_views.InstructionDetailView.as_view(), name='clinical-instruction-detail'),
    path('instructions/<int:instruction_id>/close/', instruction_views.InstructionCloseView.as_view(), name='clinical-instruction-close'),
    path('instructions/<int:instruction_id>/entries/', instruction_views.InstructionEntriesView.as_view(), name='clinical-instruction-entries'),
    # doctor (and read access for nurse/admin where noted in the view)
    path('orders/', views.OrderListCreateView.as_view(), name='clinical-orders'),
    path('orders/<int:order_id>/', views.OrderDetailView.as_view(), name='clinical-order-detail'),
    path('orders/<int:order_id>/stop/', views.OrderStopView.as_view(), name='clinical-order-stop'),
    path('orders/<int:order_id>/acknowledge/', views.OrderAcknowledgeView.as_view(), name='clinical-order-ack'),
    path('orders/<int:order_id>/associated-items/', views.OrderAssociatedItemsView.as_view(), name='clinical-order-associated-items'),
    path('orders/<int:order_id>/execution-history/', views.OrderExecutionHistoryView.as_view(), name='clinical-order-execution-history'),
    path('consultations/<int:consultation_id>/chart/', views.ConsultationChartView.as_view(), name='clinical-chart'),
    path('consultations/<int:consultation_id>/vitals-trend/', views.ConsultationVitalsTrendView.as_view(), name='clinical-vitals-trend'),
    path('exception-report/', views.ExceptionReportView.as_view(), name='clinical-exception-report'),
    path('vitals/', views.VitalsView.as_view(), name='clinical-vitals'),
    path('notes/', views.NotesView.as_view(), name='clinical-notes'),
    path('procedures/', views.ProcedureCatalogView.as_view(), name='clinical-procedures'),
    path('medicines/', views.MedicineListView.as_view(), name='clinical-medicines'),
    path('alerts/', views.AlertsView.as_view(), name='clinical-alerts'),
    path('supplies/', views.SupplyListView.as_view(), name='clinical-supplies'),
    path('shortages/', views.ShortageListView.as_view(), name='clinical-shortages'),
    path('shortages/raise/', views.ShortageRaiseView.as_view(), name='clinical-shortage-raise'),
    # Stage 2B — allergies and controlled drugs
    path('allergies/', views.AllergyListCreateView.as_view(), name='clinical-allergies'),
    path('allergies/<int:allergy_id>/deactivate/', views.AllergyDeactivateView.as_view(), name='clinical-allergy-deactivate'),
    path('allergy-check/', views.AllergyCheckView.as_view(), name='clinical-allergy-check'),
    path('orders/<int:order_id>/allergy-override/', views.OrderAllergyOverrideView.as_view(), name='clinical-order-allergy-override'),
    path('controlled-register/', views.ControlledRegisterView.as_view(), name='clinical-controlled-register'),
    # pharmacist / manager approvals (H6)
    path('backdate-requests/', views.BackdateApprovalListView.as_view(), name='clinical-backdate-list'),
    path('backdate-requests/<int:approval_id>/decide/', views.BackdateApprovalDecideView.as_view(), name='clinical-backdate-decide'),
    # Stage 5B — doctor-visit and nursing charges (held on the stay account; shown on the discharge bill only)
    path('tariffs/doctor-visits/', charge_views.VisitTariffListView.as_view(), name='clinical-tariff-visits'),
    path('tariffs/doctor-visits/<int:pk>/', charge_views.VisitTariffDetailView.as_view(), name='clinical-tariff-visit-detail'),
    path('tariffs/nursing/', charge_views.NursingTariffListView.as_view(), name='clinical-tariff-nursing'),
    path('tariffs/nursing/<int:pk>/', charge_views.NursingTariffDetailView.as_view(), name='clinical-tariff-nursing-detail'),
    path('tariffs/nursing-services/', charge_views.NursingServiceListView.as_view(), name='clinical-tariff-services'),
    path('tariffs/nursing-services/<int:pk>/', charge_views.NursingServiceDetailView.as_view(), name='clinical-tariff-service-detail'),
    path('tariffs/visit-charging/', charge_views.VisitChargingView.as_view(), name='clinical-tariff-visit-charging'),
    path('tariffs/doctor-options/', charge_views.TariffDoctorOptionsView.as_view(), name='clinical-tariff-doctor-options'),
    path('stays/<int:stay_id>/service-charges/', charge_views.StayServiceChargesView.as_view(), name='clinical-stay-service-charges'),
    path('service-charges/stays/', charge_views.ServiceChargeStaysOverviewView.as_view(), name='clinical-service-charge-stays'),
    # Stage 8 — discharge (gate, summary, completion)
    path('stays/<int:stay_id>/discharge/', discharge_views.DischargeView.as_view(), name='clinical-discharge'),
    path('stays/<int:stay_id>/discharge/initiate/', discharge_views.DischargeInitiateView.as_view(), name='clinical-discharge-initiate'),
    path('stays/<int:stay_id>/discharge/cancel/', discharge_views.DischargeCancelView.as_view(), name='clinical-discharge-cancel'),
    path('stays/<int:stay_id>/discharge/summary/', discharge_views.DischargeSummaryView.as_view(), name='clinical-discharge-summary'),
    path('stays/<int:stay_id>/discharge/prepare-bill/', discharge_views.DischargePrepareBillView.as_view(), name='clinical-discharge-prepare-bill'),
    path('stays/<int:stay_id>/discharge/complete/', discharge_views.DischargeCompleteView.as_view(), name='clinical-discharge-complete'),
    path('stays/<int:stay_id>/discharge/document/', discharge_views.DischargeDocumentView.as_view(), name='clinical-discharge-document'),
    path('service-charges/<str:kind>/<int:entry_id>/void/', charge_views.ServiceChargeVoidView.as_view(), name='clinical-service-charge-void'),
]
