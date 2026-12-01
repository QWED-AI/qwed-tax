from typing import Any, Optional

from ...models import WorkArrangement, State

class ReciprocityGuard:
    """
    Verifies State Income Tax Reciprocity Agreements.
    Example: NJ residents working in PA do NOT pay PA tax, they pay NJ tax.
    """

    def __init__(self):
        self.reciprocal_pairs = {
            (State.NJ, State.PA), (State.PA, State.NJ),
            (State.MD, State.PA), (State.PA, State.MD),
            (State.VA, State.MD), (State.MD, State.VA),
        }

    def determine_withholding_state(
        self,
        arrangement: WorkArrangement,
        claimed_withholding_state: Optional[Any] = None,
    ) -> dict:
        """
        Determines the withholding state for a work arrangement and verifies
        a claimed withholding state against it.

        Returns verified=True only when ``claimed_withholding_state`` equals
        the withholding state the guard determines (same state, or the
        residence state for a known reciprocity pair). Without a claim the
        result carries the determined state with computed_only=True and
        verified=False (#18, #75). Pairs without a modelled agreement return
        verified=False whether or not a claim is given.
        """
        residence = arrangement.residence_address.state
        work = arrangement.work_address.state
        return self._evaluate_reciprocity(residence, work, claimed_withholding_state)

    def verify_reciprocity(
        self,
        residence_state: str,
        work_state: str,
        same_state: Optional[bool] = None,
        claimed_withholding_state: Optional[Any] = None,
    ) -> dict:
        """
        Verifies a claimed withholding state for a residence/work state pair.

        Returns verified=True only when ``claimed_withholding_state`` equals
        the withholding state the guard determines, which it can do when:
        - Both states are the same (no reciprocity needed), or
        - A known reciprocity agreement exists between the states

        Returns verified=False when:
        - No claimed_withholding_state is given (computed_only=True)
        - The claim names a different or unrecognised state
        - The states are different and no reciprocity agreement exists
        - Either state is not recognized
        - same_state is given and is not a boolean, or conflicts with the
          actual state values
        """
        residence = self._coerce_state(residence_state)
        if residence is None:
            return {
                "verified": False,
                "message": f"Unknown residence state '{residence_state}'. Cannot verify reciprocity.",
            }

        work = self._coerce_state(work_state)
        if work is None:
            return {
                "verified": False,
                "message": f"Unknown work state '{work_state}'. Cannot verify reciprocity.",
            }

        if same_state is not None and (
            not isinstance(same_state, bool) or same_state != (residence == work)
        ):
            return {
                "verified": False,
                "message": (
                    "same_state claim conflicts with residence/work states. "
                    "Cannot verify reciprocity."
                ),
            }

        return self._evaluate_reciprocity(residence, work, claimed_withholding_state)

    def _evaluate_reciprocity(
        self,
        residence: State,
        work: State,
        claimed_withholding_state: Optional[Any] = None,
    ) -> dict:
        if residence == work:
            result = {
                "withholding_state": residence,
                "reason": "Employees living and working in same state pay that state tax.",
            }
        elif (residence, work) in self.reciprocal_pairs:
            result = {
                "withholding_state": residence,
                "reason": (
                    f"Reciprocity Agreement exists between {residence.value} and "
                    f"{work.value}. Withhold for Residence ({residence.value})."
                ),
            }
        else:
            return {
                "verified": False,
                "message": (
                    f"No reciprocity agreement between {residence.value} and {work.value}. "
                    f"Default withholding is for Work State ({work.value}), but the guard "
                    f"cannot verify the claimed withholding treatment without a claim to compare."
                ),
            }

        if claimed_withholding_state is None:
            result.update(
                verified=False,
                computed_only=True,
                message=(
                    "Computed withholding state only. Provide claimed_withholding_state "
                    "for deterministic verification."
                ),
            )
            return result

        claimed = self._coerce_state(claimed_withholding_state)
        if claimed is None:
            result.update(
                verified=False,
                message=(
                    f"Invalid claimed_withholding_state '{claimed_withholding_state}'. "
                    "Expected a two-letter state code."
                ),
            )
            return result

        verified = claimed == result["withholding_state"]
        result.update(
            verified=verified,
            claimed_withholding_state=claimed,
        )
        if not verified:
            result["message"] = (
                f"Withholding state mismatch: determined {result['withholding_state'].value}, "
                f"claimed {claimed.value}."
            )
        return result

    @staticmethod
    def _coerce_state(value) -> State | None:
        if isinstance(value, State):
            return value
        # ASCII only: "ﬂ".upper() == "FL", so the ligature would otherwise
        # coerce to State.FL.
        if isinstance(value, str) and value.isascii():
            try:
                return State(value.strip().upper())
            except ValueError:
                return None
        return None
