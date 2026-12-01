"""
Dealer names are unique per branch, case-insensitively.

Two layers enforce that, and they are tested separately:

* Dealer.clean() / save()  - an application check (works on every database).
* UniqueConstraint(Lower("name"), "branch") - a database-level backstop that closes the race between two
  concurrent "add dealer" requests. It is an expression index, so MySQL builds it only from 8.0.13; MariaDB
  skips it (Django system check models.W044). The DB-level tests therefore run only where the backend
  reports supports_expression_indexes, and are skipped (not failed) on MariaDB.

The DB-level tests deliberately bypass save() (and so clean()) with bulk_create, so what they hit is the index.
"""
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase, skipUnlessDBFeature

from doctor.stay_test_support import make_branch
from manager.models import Dealer


class DealerNameUniquenessAppLevelTests(TestCase):
    def setUp(self):
        self.branch = make_branch('TVM')

    def test_same_name_different_case_is_rejected_by_clean(self):
        Dealer.objects.create(branch=self.branch, name='Acme Pharma')
        with self.assertRaises(ValidationError) as ctx:
            Dealer.objects.create(branch=self.branch, name='ACME pharma')
        self.assertIn('name', ctx.exception.message_dict)
        self.assertEqual(Dealer.objects.filter(branch=self.branch).count(), 1)

    def test_same_name_at_another_branch_is_allowed(self):
        other = make_branch('KOL')
        Dealer.objects.create(branch=self.branch, name='Acme Pharma')
        Dealer.objects.create(branch=other, name='Acme Pharma')
        self.assertEqual(Dealer.objects.filter(name='Acme Pharma').count(), 2)

    def test_editing_a_dealer_does_not_collide_with_itself(self):
        d = Dealer.objects.create(branch=self.branch, name='Acme Pharma')
        d.name = 'ACME PHARMA'
        d.save()
        d.refresh_from_db()
        self.assertEqual(d.name, 'ACME PHARMA')


@skipUnlessDBFeature('supports_expression_indexes')
class DealerNameUniquenessDatabaseLevelTests(TestCase):
    def setUp(self):
        self.branch = make_branch('TVM')

    def _raw_insert(self, branch, name):
        # bulk_create skips Model.save(), hence skips full_clean(): only the database can object.
        with transaction.atomic():
            Dealer.objects.bulk_create([Dealer(branch=branch, name=name)])

    def test_database_rejects_a_case_variant_in_the_same_branch(self):
        self._raw_insert(self.branch, 'Acme Pharma')
        with self.assertRaises(IntegrityError):
            self._raw_insert(self.branch, 'ACME PHARMA')
        self.assertEqual(Dealer.objects.filter(branch=self.branch).count(), 1)

    def test_database_rejects_an_exact_duplicate_in_the_same_branch(self):
        self._raw_insert(self.branch, 'Acme Pharma')
        with self.assertRaises(IntegrityError):
            self._raw_insert(self.branch, 'Acme Pharma')

    def test_database_allows_the_same_name_in_a_different_branch(self):
        self._raw_insert(self.branch, 'Acme Pharma')
        self._raw_insert(make_branch('KOL'), 'acme pharma')
        self.assertEqual(Dealer.objects.count(), 2)
