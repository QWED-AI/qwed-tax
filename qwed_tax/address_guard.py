import re

from .models import Address, State

# A full ZIP code: five ASCII digits, optionally followed by -NNNN (ZIP+4).
# re.ASCII is load-bearing: without it \d matches any Unicode decimal digit.
_ZIP_PATTERN = re.compile(r"\d{5}(?:-\d{4})?", re.ASCII)

class AddressGuard:
    """
    Checks a ZIP code against its state using a ZIP-prefix table.
    (Stub implementation - in production would call USPS API or similar)

    A prefix table can show that a ZIP code does not belong to a state, but it
    cannot show that an address exists: CA's "96" prefix also covers Hawaii
    (967-968) and military APO/FPO codes (962-966). So the guard never returns
    verified=True. A consistent prefix returns verified=False with
    heuristic_only=True (#75).
    """

    def verify_address(self, address: Address):
        """
        Checks if Zip Code matches State (Simplified heuristic).
        """
        state = address.state

        # Simplified Zip Table
        valid_prefixes = {
            State.NY: ["10", "11", "12", "13", "14"],
            State.NJ: ["07", "08"],
            State.PA: ["15", "16", "17", "18", "19"],
            State.CA: ["90", "91", "92", "93", "94", "95", "96"],
            State.TX: ["75", "76", "77", "78", "79"],
            State.FL: ["32", "33", "34"]
        }

        if state not in valid_prefixes:
            return {"verified": False, "message": f"State {state.value} not in validation database. Address cannot be auto-verified — manual review required."}

        if not _ZIP_PATTERN.fullmatch(address.zip_code):
            return {
                "verified": False,
                "message": "Zip code is not a 5-digit ZIP or ZIP+4 code. Address cannot be checked.",
            }

        zip_prefix = address.zip_code[:2]
        if zip_prefix in valid_prefixes[state]:
            return {
                "verified": False,
                "heuristic_only": True,
                "zip_prefix_matches_state": True,
                "message": (
                    f"Zip prefix is consistent with {state.value}, but the address itself "
                    "was not verified (no postal lookup). Manual review required."
                ),
            }
        else:
            return {
                "verified": False,
                "zip_prefix_matches_state": False,
                "message": f"❌ MISMATCH: Zip {address.zip_code} does not belong to {state.value}."
            }
