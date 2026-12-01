from rest_framework.permissions import BasePermission

from authentication.permissions import _get_role


class IsDoctorOrNurse(BasePermission):
    message = "Access denied. Doctor or nurse role required."

    def has_permission(self, request, view):
        return _get_role(request.user) in ('doctor', 'nurse')


class IsAdminDoctorOrNurse(BasePermission):
    message = "Access denied."

    def has_permission(self, request, view):
        return _get_role(request.user) in ('admin', 'doctor', 'nurse')


class IsPharmacistOrManager(BasePermission):
    message = "Access denied. Pharmacist or manager role required."

    def has_permission(self, request, view):
        return _get_role(request.user) in ('pharmacist', 'manager')


class IsClinicalAlertViewer(BasePermission):
    message = "Access denied."

    def has_permission(self, request, view):
        return _get_role(request.user) in ('doctor', 'nurse', 'pharmacist', 'manager')


class IsPharmacistManagerOrAdmin(BasePermission):
    message = "Access denied. Pharmacist, manager or admin role required."

    def has_permission(self, request, view):
        return _get_role(request.user) in ('pharmacist', 'manager', 'admin')


class IsManagerOrAdmin(BasePermission):
    message = "Access denied. Manager or admin role required."

    def has_permission(self, request, view):
        return _get_role(request.user) in ('manager', 'admin')
