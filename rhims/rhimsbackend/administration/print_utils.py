"""
Shared helpers so every printable document (consultation bill, pharmacy
bill, lab bill, stay bill, payment / deposit receipt) can show the same
branch masthead: branch name, address and phone, taken from the Branch
Management record instead of being hardcoded on the frontend.
"""
from rest_framework import serializers


def branch_print_header(branch):
    """Plain-dict masthead for documents built by hand (not by a serializer)."""
    if branch is None:
        return {'name': None, 'code': None, 'address': None, 'phone': None}
    return {
        'name': branch.name,
        'code': getattr(branch, 'code', None),
        'address': getattr(branch, 'address', None),
        'phone': getattr(branch, 'phone', None),
    }


class BranchPrintHeaderMixin(serializers.Serializer):
    """
    Adds read-only branch_name / branch_address / branch_phone to any
    ModelSerializer whose model has a `branch` FK. When the serializer
    uses an explicit `fields` list, add these three names to it.
    """
    branch_name = serializers.SerializerMethodField(read_only=True)
    branch_address = serializers.SerializerMethodField(read_only=True)
    branch_phone = serializers.SerializerMethodField(read_only=True)

    def get_branch_name(self, obj):
        return obj.branch.name if getattr(obj, 'branch_id', None) else None

    def get_branch_address(self, obj):
        return obj.branch.address if getattr(obj, 'branch_id', None) else None

    def get_branch_phone(self, obj):
        return obj.branch.phone if getattr(obj, 'branch_id', None) else None
