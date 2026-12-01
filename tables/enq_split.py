"""Split the old combined LIST PID value 'ENQUIRY_NO/QUOTATION_NO' into enquiry number and quotation number.

Examples
    "ENQ/2024/10/1611"                          -> ("ENQ/2024/10/1611", "")
    "- ENQ/2023/07/943\\n- FFI_23000206R2"       -> ("ENQ/2023/07/943", "FFI_23000206R2")
    "ENQ/2026/06/2522 / 26000153R1"             -> ("ENQ/2026/06/2522", "26000153R1")
    "REPEAT ORDER \\nENQ/2024/03/1345"           -> ("REPEAT ORDER\\nENQ/2024/03/1345", "")
    "448"                                       -> ("448", "")          old short enquiry numbers
    "26000301" / "FFI_26000301"                 -> ("", "...")          quotation only
    anything not recognised                     -> (value, "")          stays in enquiry, nothing lost
"""
import re

ENQ_RE = re.compile(r"(?i)\bENQ/\d{4}/\d{1,2}/\d+")
QUO_RE = re.compile(r"(?i)(?<!\d)(?:FF[IE][ _]?)?2\d000\d{3,4}(?:[ _]?R[\dI]+)?(?:-\d+)?(?!\d)")
REPEAT_RE = re.compile(r"(?i)\bREPEAT\s+ORDER\b")


def split_enquiry_quotation(value):
    if value is None:
        return "", ""
    raw = str(value)
    text = raw.strip().strip("\"'").strip()
    if not text:
        return raw.strip(), ""
    enqs = [m.group(0).upper() for m in ENQ_RE.finditer(text)]
    rest = ENQ_RE.sub(" ", text)
    quos = [m.group(0).strip() for m in QUO_RE.finditer(rest)]
    if not enqs and not quos:
        return raw.strip(), ""
    enq_parts = []
    if REPEAT_RE.search(text):
        enq_parts.append("REPEAT ORDER")
    for e in enqs:
        if e not in enq_parts:
            enq_parts.append(e)
    quo_parts = []
    for q in quos:
        if q not in quo_parts:
            quo_parts.append(q)
    return "\n".join(enq_parts), "\n".join(quo_parts)
