import re
import unicodedata
from decimal import (
    ROUND_HALF_EVEN,
    ROUND_HALF_UP,
    Context,
    Decimal,
    DivisionByZero,
    InvalidOperation,
    Overflow,
    localcontext,
)
from typing import Any, Dict, List, Optional, Tuple

from qwed_tax.audit import POEM_CBDT_6_2017, POEM_SECTION_6_3, build_trace
from qwed_tax.canonical import has_unpaired_surrogate
from qwed_tax.claims import canonical_claim_token
from qwed_tax.diagnostics import TaxDiagnosticResult, trace_constraint_id, trace_inputs
from qwed_tax.numeric import (
    INEXACT_ARITHMETIC_MESSAGE,
    decimal_evidence,
    decimal_text,
    exact_arithmetic,
    parse_decimal_input,
)

RATIO_SCALE = Decimal("0.0001")

# Fixed context for the display ratios (the Python default precision), so
# they do not depend on the caller's decimal context.
_RATIO_CONTEXT = Context(
    prec=28,
    rounding=ROUND_HALF_EVEN,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)

# Closed vocabulary for claimed_residency (case-insensitive; spaces, hyphens
# and underscores ignored), e.g. "NON_RESIDENT", "non-resident", "Resident".
_RESIDENCY_CLAIMS: Dict[str, str] = {
    "RESIDENT": "RESIDENT",
    "NONRESIDENT": "NON_RESIDENT",
}

# Where key management sits is a structured fact: key_management_in_india
# (bool). key_management_location is free text, and the guard reads only one
# thing from it: exactly "India" in ASCII (any case, surrounding ASCII
# whitespace) means India. No other text can establish "outside India"
# ("Mumbai", "New Delhi" and "Bombay" are in India), so where residency
# depends on it (a foreign company that fails ABOI) such text needs the
# boolean or fails closed. Text that mentions India in another form
# ("Mumbai, India", "I.N.D.I.A", "IN") contradicts key_management_in_india=False
# and fails closed on every path.
# India or Bharat as a whole token. Letters may be split by punctuation or
# other non-letters ("I.N.D.I.A"), or spaced out one by one ("I N D I A"),
# but multi-letter words separated only by spaces stay separate ("in DIA" is
# not India), and a longer word does not match ("Indiana"). See _names_india.
_INDIA_NAMES = frozenset({"INDIA", "BHARAT"})
# Compatibility forms that are the same letter in another shape (full-width,
# half-width, mathematical fonts) fold into the word they are part of. Any
# other compatibility character (superscript or subscript marks, circled
# letters, ligatures) folds as a separate piece, so it cannot glue a letter
# onto a name it sits next to.
_SAME_LETTER_TAGS = ("<wide>", "<narrow>", "<font>")
# Spaces in a location: ASCII space, tab and line breaks, and the Unicode
# space and line separators (no-break space, ideographic space, ...).
# str.split() would also treat the control characters U+001C-U+001F and
# U+0085 as whitespace, which would let them split a name ("IN" + U+001C +
# "DIA") without counting as a joining gap; here they join like punctuation.
_SPACES = re.compile(
    "[\t\n\v\f\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]+"
)
# Characters read as "-" in an India subdivision code ("IN-MH"), besides
# Unicode dash punctuation: minus signs, which are maths symbols.
_CODE_DASHES = frozenset("\u2212\u02d7\u2796\u2043")
_LETTER_RUN = re.compile(r"[A-Z]+")
# India's ISO 3166 codes (alpha-2, alpha-3, numeric, or an ISO 3166-2
# subdivision such as "IN-MH"), matched with spaces removed. IN, IND and 356
# count only as the whole location, so the word "in" inside a sentence, the
# state in "Indianapolis, IN, USA" or the street number in "356, Orchard
# Road" is not read as India. A subdivision code (IN-XX) is distinctive, so
# it also counts as one part of a location ("Pune, IN-MH").
# Assigned ISO 3166-2:IN subdivision codes (states and union territories),
# with both the codes ISO replaced in 2023 (CT, OR, TG, UT) and their new
# forms (CG, OD, TS, UK), the pre-2020 DD and DN, and UL (Uttaranchal, the
# earlier code for Uttarakhand). A generic IN-XX would
# also catch US state pairs such as "IN-MI" (Indiana-Michigan).
_INDIA_SUBDIVISIONS = (
    "AN|AP|AR|AS|BR|CG|CH|CT|DD|DH|DL|DN|GA|GJ|HP|HR|JH|JK|KA|KL|LA|LD|MH|ML|MN|MP|MZ|"
    "NL|OD|OR|PB|PY|RJ|SK|TG|TN|TR|TS|UK|UL|UP|UT|WB"
)
_INDIA_CODE_TEXT = re.compile(r"IN|IND|356|IN-(?:" + _INDIA_SUBDIVISIONS + ")")
_INDIA_SUBDIVISION = re.compile(r"IN-(?:" + _INDIA_SUBDIVISIONS + ")")
# A location's parts, for the whole-part check: a part that spells India or
# Bharat, or an India subdivision code, once its spaces are removed
# ("Pune, IN DIA", "Pune, IN - MH") names India.
_PART_SEPARATORS = re.compile(r"[,;/|()\[\]]")

_LOCATION_NEEDS_FLAG = (
    "Provide key_management_in_india (true or false). key_management_location is free "
    'text; only "India" is read from it, and no other text can establish that key '
    "management is outside India."
)

# The only audit-trace outcomes a VERIFIED residency can carry.
_VERIFIABLE_OUTCOMES = frozenset({"RESIDENCY_DETERMINED", "DOMESTIC_COMPANY"})

class PoEMGuard:
    """
    Deterministic Guard for Place of Effective Management (PoEM).
    Used to determine tax residency of foreign companies.
    Ref: CBDT Circular 6 of 2017 (India), OECD Models.
    """

    def determine_residency(self,
                          company_name: str,
                          is_foreign_incorp: bool,
                          turnover_total: Any,
                          turnover_outside_india: Any,
                          assets_total: Any,
                          assets_outside_india: Any,
                          employees_total: int,
                          employees_outside_india: int,
                          payroll_total: Any,
                          payroll_outside_india: Any,
                          key_management_location: Optional[str] = None,
                          claimed_residency: Optional[str] = None,
                          *,
                          key_management_in_india: Optional[bool] = None) -> Dict[str, Any]:
        """
        Determine if a foreign company is a Resident via PoEM, and verify a
        claimed residency against it.

        Returns verified=True only when ``claimed_residency`` ("RESIDENT" or
        "NON_RESIDENT") equals the residency the guard determines. Without a
        claim the result carries the determined residency with
        computed_only=True and verified=False (#18, #75).

        Rule (India):
        Foreign Company is Resident IF:
        1. Numeric turnover, asset, and payroll fields are well-formed.
        2. Fails "Active Business Outside India" (ABOI) test.
           ABOI Criteria (ALL must be true):
           - Assets Outside India > 50% (less than 50% in India)
           - Employees Outside India > 50%
           - Payroll Outside India > 50%
           (CBDT Circular 6 of 2017 requires less than 50% in India, so
           exactly 50% outside does not satisfy ABOI.)

        AND
        3. Place of Effective Management is in India.

        Where key management sits is given by ``key_management_in_india``
        (bool). ``key_management_location`` is free text and is read only for
        exactly "India" in ASCII (any case, surrounding spaces, tabs or line
        breaks; a no-break space, a control character or other non-ASCII
        character makes it unreadable without the boolean). The
        boolean is needed only where residency depends on where key
        management sits, that is for a foreign company that fails ABOI; there,
        any other text without the boolean fails closed.

        Malformed inputs fail closed on every path, including a domestic
        company: ``company_name`` must be text (the domestic proof binds it),
        ``key_management_in_india`` must be a boolean or omitted,
        ``key_management_location`` must be text or omitted, and text naming
        India contradicts ``key_management_in_india=False``. Text in either
        field must also be valid Unicode: an unpaired surrogate has no
        canonical form, so the proof could not bind it (#58).
        """

        if not isinstance(is_foreign_incorp, bool):
            return self._unverifiable("is_foreign_incorp must be a boolean.")
        if not issubclass(type(company_name), str):
            # The domestic proof binds the company name; a non-text name
            # would be recorded as null and shared by every such company.
            # The real type, not __class__: an object that only claims to
            # be text (a Mock(spec=str) does) is not text (CodeRabbit on #103).
            return self._unverifiable("company_name must be text.")
        # Plain text from here on, so a str subclass's own methods cannot
        # change what is checked or recorded (cubic on #103).
        company_name = str.__str__(company_name)
        if has_unpaired_surrogate(company_name):
            return self._unverifiable("company_name must be text without unpaired surrogates.")
        if key_management_in_india is not None and not isinstance(key_management_in_india, bool):
            return self._unverifiable(
                "key_management_in_india must be a boolean.",
                self._location_evidence(key_management_location, key_management_in_india),
            )
        # A non-text location, or text naming India with the flag false, is
        # refused on every path, even where the location does not decide
        # residency (a domestic company, or one that satisfies ABOI).
        input_error = self._location_input_error(
            self._location_kind(key_management_location), key_management_in_india
        )
        if input_error is not None:
            return self._unverifiable(
                input_error, self._location_evidence(key_management_location, key_management_in_india)
            )

        if not is_foreign_incorp:
            return self._apply_claim(
                {
                    "residency": "RESIDENT",
                    "reason": "Incorporated in India",
                },
                POEM_SECTION_6_3,
                "DOMESTIC_COMPANY",
                {
                    "company_name": company_name,
                    "residency": "RESIDENT",
                    # Checked above, so the proof binds them too.
                    "key_management_location": self._trace_text(key_management_location),
                    "key_management_in_india": key_management_in_india,
                },
                claimed_residency,
            )

        parsed_values, error = self._parse_numeric_values(
            turnover_total,
            turnover_outside_india,
            assets_total,
            assets_outside_india,
            payroll_total,
            payroll_outside_india,
        )
        if error:
            return error

        employee_error = self._validate_employee_counts(
            employees_total, employees_outside_india
        )
        if employee_error:
            return employee_error

        value_error = self._validate_numeric_bounds(parsed_values)
        if value_error:
            return value_error

        # ABOI Test Checks
        # Note: 'Passive Income' check requires P&L data, here we simplify to Asset/Emp ratios as critical proxy.

        # The display ratios go into the hashed trace, so compute them in a
        # fixed context: the caller's precision or traps must not change the
        # proof_ref, or raise here.
        with localcontext(_RATIO_CONTEXT):
            raw_assets_ratio, raw_emp_ratio, raw_payroll_ratio = self._compute_raw_ratios(
                parsed_values, employees_total, employees_outside_india
            )
            assets_ratio, emp_ratio, payroll_ratio = self._quantize_ratios(
                raw_assets_ratio, raw_emp_ratio, raw_payroll_ratio
            )

        # The 50% tests compare exactly (outside * 2 > total). The ratios
        # above are rounded to 28 digits, so a ratio just under 50% could
        # round up to 0.5; they are kept for display only.
        try:
            is_aboi = (
                self._more_than_half(parsed_values["assets_outside"], parsed_values["assets_total"])
                and self._more_than_half(Decimal(employees_outside_india), Decimal(employees_total))
                and self._more_than_half(parsed_values["payroll_outside"], parsed_values["payroll_total"])
            )
        except ValueError:
            return self._unverifiable(INEXACT_ARITHMETIC_MESSAGE)

        residency, reason, location_error = self._residency(
            is_aboi, key_management_location, key_management_in_india
        )
        if location_error is not None:
            return self._unverifiable(
                location_error, self._location_evidence(key_management_location, key_management_in_india)
            )

        return self._apply_claim(
            {
                "residency": residency,
                "is_aboi": is_aboi,
                "metrics": {
                    "assets_outside_ratio": decimal_text(assets_ratio),
                    "employees_outside_ratio": decimal_text(emp_ratio),
                    "payroll_outside_ratio": decimal_text(payroll_ratio),
                },
                "reason": reason,
            },
            POEM_CBDT_6_2017,
            "RESIDENCY_DETERMINED",
            {
                "residency": residency,
                "is_aboi": is_aboi,
                "assets_outside_ratio": decimal_text(assets_ratio),
                "employees_outside_ratio": decimal_text(emp_ratio),
                "payroll_outside_ratio": decimal_text(payroll_ratio),
                # Exact amounts behind the 50% tests; the ratios above are
                # rounded, so 49.999...% and 50% would hash the same.
                "assets_total": decimal_evidence(parsed_values["assets_total"]),
                "assets_outside_india": decimal_evidence(parsed_values["assets_outside"]),
                "employees_total": decimal_evidence(Decimal(employees_total)),
                "employees_outside_india": decimal_evidence(Decimal(employees_outside_india)),
                "payroll_total": decimal_evidence(parsed_values["payroll_total"]),
                "payroll_outside_india": decimal_evidence(parsed_values["payroll_outside"]),
                "key_management_location": self._trace_text(key_management_location),
                "key_management_in_india": key_management_in_india,
            },
            claimed_residency,
        )

    @staticmethod
    def _residency(
        is_aboi: bool, location: Any, in_india: Optional[bool]
    ) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """(residency, reason, None), or (None, None, error) when where key
        management sits cannot be established."""
        if is_aboi:
            # If Active Business is Outside India, PoEM is presumed Outside UNLESS majority board meetings in India.
            # For this guard, if ABOI is True, we generally treat as NON_RESIDENT unless forced.
            # Malformed or contradictory location inputs were refused earlier.
            return "NON_RESIDENT", "Company satisfies Active Business Outside India (ABOI) test.", None
        # Failed ABOI. Residency depends on where key management sits.
        management_in_india, location_error = PoEMGuard._resolve_management(location, in_india)
        if location_error is not None:
            return None, None, location_error
        if management_in_india:
            return "RESIDENT", "Fails ABOI test AND Key Management is in India (PoEM established).", None
        # Even if fails ABOI, if decisions are taken outside India, then Non-Resident.
        return "NON_RESIDENT", "Fails ABOI test BUT Key Management is Outside India.", None

    def _apply_claim(
        self,
        result: Dict[str, Any],
        rule: Any,
        outcome: str,
        trace_inputs: Dict[str, Any],
        claimed_residency: Optional[str],
    ) -> Dict[str, Any]:
        """Compare claimed_residency with the determined residency."""
        if claimed_residency is None:
            result.update(
                verified=False,
                computed_only=True,
                error="Computed residency only. Provide claimed_residency (RESIDENT or NON_RESIDENT) for deterministic verification.",
                audit_trace=build_trace(rule, outcome, trace_inputs),
            )
            return result

        claimed = canonical_claim_token(claimed_residency, _RESIDENCY_CLAIMS)
        if claimed is None:
            result.update(
                verified=False,
                error="Invalid claimed_residency. Expected RESIDENT or NON_RESIDENT.",
                audit_trace=build_trace(rule, "INVALID_CLAIM", trace_inputs),
            )
            return result

        verified = claimed == result["residency"]
        result.update(
            verified=verified,
            claimed_residency=claimed,
            error=None if verified else (
                f"Residency mismatch: determined {result['residency']}, claimed {claimed}."
            ),
            audit_trace=build_trace(rule, outcome, {**trace_inputs, "claimed_residency": claimed}),
        )
        return result

    @staticmethod
    def _more_than_half(part: Decimal, total: Decimal) -> bool:
        if total <= 0:
            return False
        with exact_arithmetic():
            return part * 2 > total

    @staticmethod
    def _location_kind(location: Any) -> str:
        """Classify key_management_location text.

        "absent" (None or blank), "invalid" (not a string), "malformed" (text
        with an unpaired surrogate), "india" (exactly
        India, ASCII), "mentions_india" (India or Bharat as a token, spaced or
        punctuated, in any text including non-ASCII text such as "Mumbai,
        India — HQ"; IN, IND or 356 as the whole text; or an assigned India
        subdivision code such as IN-MH as the whole text or as one part of
        it, "Pune, IN-MH"), or "other".
        """
        if location is None:
            return "absent"
        # The real type, then the plain text: neither a look-alike nor a
        # str subclass's own methods decide the class (#103 review).
        if not issubclass(type(location), str):
            return "invalid"
        location = str.__str__(location)
        if has_unpaired_surrogate(location):
            return "malformed"
        if not location.strip():
            return "absent"
        normalized = PoEMGuard._collapse_spaces(location)
        if location.isascii() and normalized == "INDIA":
            return "india"
        # The conflict check reads the text two ways, and a mention in either
        # counts. Folded character by character (see _fold_char): same-letter
        # shapes such as full-width join their word, so "India" + full-width
        # "napolis" is INDIANAPOLIS, while any other compatibility character
        # stays apart, so "India" or full-width INDIA followed by U+00AA is
        # still INDIA; other non-ASCII characters (Cyrillic, controls) are kept
        # and separate letter runs. And NFKC on the whole string with every
        # dash read as "-", so a code written with compatibility characters or
        # another dash stays whole ("IN" + small hyphen U+FE63 or hyphen U+2010
        # + "MH" is IN-MH). The exact reading above still needs ASCII.
        readings = (
            PoEMGuard._collapse_spaces("".join(PoEMGuard._fold_char(ch) for ch in location)),
            PoEMGuard._collapse_spaces(
                "".join(
                    "-" if unicodedata.category(ch) == "Pd" or ch in _CODE_DASHES else ch
                    for ch in unicodedata.normalize("NFKC", location)
                )
            ),
        )
        if any(
            PoEMGuard._names_india(text)
            or PoEMGuard._part_is_india(text)
            or _INDIA_CODE_TEXT.fullmatch(text.replace(" ", ""))
            for text in readings
        ):
            return "mentions_india"
        return "other"

    @staticmethod
    def _collapse_spaces(text: str) -> str:
        """Upper-cased text with runs of spaces (see _SPACES: ASCII space, tab
        and line breaks, and Unicode space and line separators) as one space,
        trimmed. Control characters are kept."""
        return _SPACES.sub(" ", text).strip(" ").upper()

    @staticmethod
    def _part_is_india(text: str) -> bool:
        """True when the whole location, or a part of it between commas,
        semicolons, slashes or brackets, spells INDIA or BHARAT, or an India
        subdivision code, once its spaces are removed ("IN DIA",
        "Pune, IN DIA", "Pune, IN - MH").

        Prose keeps spaces as word boundaries ("Board meets in DIA, Denver"
        has the parts BOARDMEETSINDIA and DENVER), but a part that is only a
        split country name is ambiguous, so it counts as a mention. The short
        codes IN, IND and 356 are not matched per part: "IN" in
        "Indianapolis, IN, USA" is Indiana, and "356" in "356, Orchard Road"
        is a street number.
        """
        for part in _PART_SEPARATORS.split(text):
            squeezed = part.replace(" ", "")
            if squeezed in _INDIA_NAMES or _INDIA_SUBDIVISION.fullmatch(squeezed):
                return True
        return False

    @staticmethod
    def _fold_char(ch: str) -> str:
        """One character for the folded reading of a location."""
        if ch.isascii():
            return ch
        folded = unicodedata.normalize("NFKC", ch)
        if folded == ch or unicodedata.decomposition(ch).startswith(_SAME_LETTER_TAGS):
            return folded
        return " " + folded + " "

    @staticmethod
    def _names_india(normalized: str) -> bool:
        """True when joined letter runs spell INDIA or BHARAT exactly.

        A run is a maximal stretch of A-Z. Two neighbouring runs join when
        the gap between them holds a non-space character ("I.N.D.I.A",
        "IN-DIA") or at least one of them is a single letter ("I N D I A",
        "I N D IA"). Two multi-letter words separated only by spaces do not
        join here, so "Board meets in DIA, Denver" does not name India; a
        part that is only a split name ("Pune, IN DIA") is caught by
        _part_is_india instead. A match starts and ends on run
        boundaries, so "Indiana" and "Mumbaiindia" do not match. The scan
        keeps only the last few joined runs, so it is linear in time and
        constant in memory.
        """
        longest = max(len(name) for name in _INDIA_NAMES)
        chain: List[str] = []
        previous_end = -1
        previous_single = False
        for match in _LETTER_RUN.finditer(normalized):
            run = match.group()
            joins = previous_end >= 0 and (
                bool(normalized[previous_end:match.start()].replace(" ", ""))
                or previous_single
                or len(run) == 1
            )
            chain = (chain + [run])[-longest:] if joins else [run]
            previous_end, previous_single = match.end(), len(run) == 1
            if PoEMGuard._chain_ends_in_india(chain, longest):
                return True
        return False

    @staticmethod
    def _chain_ends_in_india(chain: List[str], longest: int) -> bool:
        """True when the last runs of `chain`, joined, spell an India name."""
        suffix = ""
        for run in reversed(chain):
            suffix = run + suffix
            if len(suffix) > longest:
                return False
            if suffix in _INDIA_NAMES:
                return True
        return False

    @staticmethod
    def _location_input_error(kind: str, in_india: Optional[bool]) -> Optional[str]:
        """Malformed or self-contradictory location inputs, on any path."""
        if kind == "invalid":
            return "key_management_location must be text, or omitted."
        if kind == "malformed":
            return "key_management_location must be text without unpaired surrogates."
        if in_india is False and kind in ("india", "mentions_india"):
            return "key_management_in_india is false, but key_management_location names India."
        return None

    @staticmethod
    def _resolve_management(location: Any, in_india: Optional[bool]) -> Tuple[Optional[bool], Optional[str]]:
        """Where key management sits: (in_india, None), or (None, reason)."""
        kind = PoEMGuard._location_kind(location)
        input_error = PoEMGuard._location_input_error(kind, in_india)
        if input_error is not None:
            return None, input_error
        if in_india is None:
            # Free text alone: only exactly "India" can be read from it.
            if kind == "india":
                return True, None
            return None, _LOCATION_NEEDS_FLAG
        return in_india, None

    @staticmethod
    def _trace_text(value: Any) -> Optional[str]:
        """A free-text input for the hashed trace: the text, or None when it
        is not a string or has an unpaired surrogate (either would make the
        proof unhashable). A str subclass is recorded as its plain text."""
        if not issubclass(type(value), str):
            return None
        text = str.__str__(value)
        return None if has_unpaired_surrogate(text) else text

    @staticmethod
    def to_diagnostic(result: Dict[str, Any]) -> TaxDiagnosticResult:
        """Convert a legacy determine_residency() dict to TaxDiagnosticResult.

        VERIFIED (with proof_ref) only for a matched claimed_residency. A
        computed-only result, or one that carries no claim, is UNVERIFIABLE.
        """
        audit_trace = result.get("audit_trace")

        if result.get("computed_only"):
            return TaxDiagnosticResult.unverifiable(
                agent_message="PoEM residency was determined but not verified against a claim.",
                developer_fields={
                    "constraint_id": trace_constraint_id(audit_trace, "POEM_COMPUTED_ONLY"),
                    "audit_trace": audit_trace,
                    "residency": result.get("residency"),
                    "is_aboi": result.get("is_aboi"),
                    "metrics": result.get("metrics"),
                    "reason": result.get("reason"),
                },
            )

        if result.get("verified") is not True:
            return TaxDiagnosticResult.blocked(
                agent_message="PoEM residency verification could not be completed.",
                developer_fields={
                    "constraint_id": trace_constraint_id(audit_trace, "POEM_UNKNOWN"),
                    "audit_trace": audit_trace,
                    "residency": result.get("residency"),
                    "reason": result.get("reason"),
                    "error": result.get("error"),
                    "claimed_residency": result.get("claimed_residency"),
                },
            )

        if audit_trace is None:
            raise ValueError(
                "VERIFIED result requires audit_trace — "
                "use UNVERIFIABLE if no evidence was established."
            )

        if result.get("claimed_residency") is None:
            return TaxDiagnosticResult.unverifiable(
                agent_message="PoEM residency was not verified against a claim.",
                developer_fields={
                    "constraint_id": trace_constraint_id(audit_trace, "POEM_UNKNOWN"),
                    "audit_trace": audit_trace,
                    "residency": result.get("residency"),
                    "reason": result.get("reason"),
                },
            )

        inputs = trace_inputs(audit_trace)
        claimed = result.get("claimed_residency")
        if not (
            trace_constraint_id(audit_trace, "")
            and audit_trace.get("outcome") in _VERIFIABLE_OUTCOMES
            and claimed in _RESIDENCY_CLAIMS.values()
            and claimed == result.get("residency")
            and claimed == inputs.get("residency")
            and claimed == inputs.get("claimed_residency")
        ):
            # A hand-edited dict whose claim differs from the determined
            # residency (in the result or the hashed trace) must not pass.
            return TaxDiagnosticResult.blocked(
                agent_message="PoEM residency verification could not be completed.",
                developer_fields={
                    "constraint_id": trace_constraint_id(audit_trace, "POEM_UNKNOWN"),
                    "audit_trace": audit_trace,
                    "error": "Claimed residency does not match the determined residency.",
                },
            )

        return TaxDiagnosticResult.verified(
            agent_message="PoEM residency verified.",
            developer_fields={
                "constraint_id": trace_constraint_id(audit_trace, "POEM_UNKNOWN"),
                "statute": audit_trace.get("statute"),
                "jurisdiction": audit_trace.get("jurisdiction"),
                "audit_trace": audit_trace,
                "residency": result.get("residency"),
                "is_aboi": result.get("is_aboi"),
                "metrics": result.get("metrics"),
                "reason": result.get("reason"),
                "claimed_residency": result.get("claimed_residency"),
            },
            evidence=audit_trace,
        )

    def _parse_numeric_values(
        self,
        turnover_total: Any,
        turnover_outside_india: Any,
        assets_total: Any,
        assets_outside_india: Any,
        payroll_total: Any,
        payroll_outside_india: Any,
    ) -> tuple[Dict[str, Decimal] | None, Dict[str, Any] | None]:
        try:
            # Turnover fields are currently validated for input-shape hygiene only; ABOI uses asset, employee, and payroll ratios.
            parse_decimal_input(turnover_total, "turnover_total")
            parse_decimal_input(turnover_outside_india, "turnover_outside_india")
            return (
                {
                    "assets_total": parse_decimal_input(assets_total, "assets_total"),
                    "assets_outside": parse_decimal_input(assets_outside_india, "assets_outside_india"),
                    "payroll_total": parse_decimal_input(payroll_total, "payroll_total"),
                    "payroll_outside": parse_decimal_input(payroll_outside_india, "payroll_outside_india"),
                },
                None,
            )
        except ValueError as exc:
            return None, self._unverifiable(str(exc))

    def _validate_employee_counts(
        self, employees_total: int, employees_outside_india: int
    ) -> Dict[str, Any] | None:
        for count in (employees_total, employees_outside_india):
            if isinstance(count, bool) or not isinstance(count, int):
                return self._unverifiable("employee counts must be non-negative integers.")
        if employees_total < 0 or employees_outside_india < 0:
            return self._unverifiable("employee counts must be non-negative integers.")
        if employees_outside_india > employees_total:
            return self._unverifiable(
                "employees_outside_india cannot exceed employees_total."
            )
        return None

    def _validate_numeric_bounds(
        self, values: Dict[str, Decimal]
    ) -> Dict[str, Any] | None:
        if values["assets_total"] < 0 or values["assets_outside"] < 0:
            return self._unverifiable("asset values must be non-negative numeric values.")
        if values["assets_outside"] > values["assets_total"]:
            return self._unverifiable(
                "assets_outside_india cannot exceed assets_total."
            )
        if values["payroll_total"] < 0 or values["payroll_outside"] < 0:
            return self._unverifiable(
                "payroll values must be non-negative numeric values."
            )
        if values["payroll_outside"] > values["payroll_total"]:
            return self._unverifiable(
                "payroll_outside_india cannot exceed payroll_total."
            )
        return None

    def _compute_raw_ratios(
        self,
        values: Dict[str, Decimal],
        employees_total: int,
        employees_outside_india: int,
    ) -> tuple[Decimal, Decimal, Decimal]:
        assets_ratio = (
            values["assets_outside"] / values["assets_total"]
            if values["assets_total"] > Decimal("0")
            else Decimal("0")
        )
        emp_ratio = (
            Decimal(employees_outside_india) / Decimal(employees_total)
            if employees_total > 0
            else Decimal("0")
        )
        payroll_ratio = (
            values["payroll_outside"] / values["payroll_total"]
            if values["payroll_total"] > Decimal("0")
            else Decimal("0")
        )
        return assets_ratio, emp_ratio, payroll_ratio

    def _quantize_ratios(
        self, assets_ratio: Decimal, emp_ratio: Decimal, payroll_ratio: Decimal
    ) -> tuple[Decimal, Decimal, Decimal]:
        return (
            assets_ratio.quantize(RATIO_SCALE, rounding=ROUND_HALF_UP).normalize(),
            emp_ratio.quantize(RATIO_SCALE, rounding=ROUND_HALF_UP).normalize(),
            payroll_ratio.quantize(RATIO_SCALE, rounding=ROUND_HALF_UP).normalize(),
        )

    def _unverifiable(self, reason: str, evidence: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return {
            "verified": False,
            "residency": "UNVERIFIABLE",
            "reason": reason,
            "audit_trace": build_trace(
                POEM_CBDT_6_2017, "INPUT_VALIDATION_FAILED", {"reason": reason, **(evidence or {})}
            ),
        }

    def _location_evidence(self, location: Any, in_india: Any) -> Dict[str, Any]:
        """Sanitised location inputs for a rejected decision's trace."""
        return {
            "key_management_location": self._trace_text(location),
            "key_management_in_india": in_india if isinstance(in_india, bool) else None,
        }
