"""Statutory GST limits shared by the GST guards (#76).

InputCreditGuard caps tax paid at MAX_GST_RATE of the taxable value, and
GSTGuard.verify_gst_split rejects a gst_rate above it, so both read the bound
from here and cannot drift apart.

Every value is a literal: deriving one with Decimal arithmetic at import time
would run in the importing application's Decimal context, and a strict one
(low precision with Rounded trapped) would make `import qwed_tax` raise.
tests/test_numeric_domain.py checks that the forms agree.
"""

from decimal import Decimal

# The highest GST any supply can carry: CGST and SGST/UTGST are each capped at
# 20% (CGST Act, Section 9(1) and the SGST/UTGST Acts) and IGST at 40% (IGST
# Act, Section 5(1)). Compensation cess is not GST and is outside this bound.
MAX_GST_RATE = Decimal("0.40")

# The cap on each of CGST and SGST/UTGST: half of MAX_GST_RATE.
MAX_HALF_GST_RATE = Decimal("0.20")

# MAX_GST_RATE as a percentage, the unit verify_gst_split takes gst_rate in.
MAX_GST_RATE_PERCENT = Decimal("40")

# MAX_GST_RATE_PERCENT as text, for messages and audit evidence.
MAX_GST_RATE_TEXT = "40%"
