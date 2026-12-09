"""Where a field on a read-back starts and ends: one reading for every check.

A field starts at the start of a line or after a ``|``, ``;`` or ``,`` and
runs up to the next one. A ``,`` or ``;`` inside a value (``Ships Monday;
call at 10:30``, ``Ships Monday; see https://example.test``, ``Delta Co,
West``) ends it only before another ``Label:``, which never holds a time
or a URI. The runtime's field reader and the obligation matcher both read
fields here.
"""

from __future__ import annotations

import re

#: A list bullet, one class for every pattern that reads one.
_BULLET = r"[-*•·▪◦–—]"

#: A list bullet or number before a field (``• Name:``, ``1. Name:``, ``2) Name:``).
_LIST_MARK = rf"(?:(?:{_BULLET}|\d{{1,3}}[.)])[^\S\n]+)?"

#: The start of a line or field, where a label counts, after any list mark.
_FIELD_START = rf"(?:^|[\n\r|;,])[^\S\n]*{_LIST_MARK}"

#: Registered and widely used URI schemes (``sms:5550101``, ``xmpp:room``,
#: ``Matrix:room``, ``im:team@example.test``), in any case: every permanent
#: IANA scheme and the common provisional ones apps link with. A
#: ``scheme:rest`` token is a URI only for one of these or a ``://``, so any
#: other word before a colon (``Order Number:12345``, ``status:Cancelled``,
#: ``priority:High``) is a label's.
_URI_SCHEME_NAMES = (
    # Permanent (IANA, 2026-12; ``info``, historical since, kept).
    "aaa aaas about acap acct cap cid coap coap+tcp coap+ws coaps coaps+tcp "
    "coaps+ws crid data dav dict dns doi dtn example file ftp geo go gopher "
    "h323 http https iax icap im imap info ipn ipp ipps iris iris.beep "
    "iris.lwz iris.xpc iris.xpcs jabber ldap leaptofrogans mailto mid msrp "
    "msrps mt mtqp mupdate news nfs ni nih nntp opaquelocktoken pkcs11 pop "
    "pres reload rtsp rtsps rtspu service session shttp sieve sip sips sms "
    "snmp soap.beep soap.beeps stun stuns tag tel telnet tftp thismessage tip "
    "tn3270 turn turns tv urn vemmi vnc ws wss xcon xcon-userid xmlrpc.beep "
    "xmlrpc.beeps xmpp z39.50r z39.50s "
    # Provisional and widely used.
    "blob discord facetime ftps git irc ircs ldaps magnet matrix sftp signal "
    "skype slack ssh teams tg whatsapp zoommtg"
).split()

#: :data:`_URI_SCHEME_NAMES` as one alternation, longest first.
_URI_SCHEMES = "|".join(
    re.escape(s) for s in sorted(set(_URI_SCHEME_NAMES), key=lambda s: (-len(s), s))
)

#: A known scheme (:data:`_URI_SCHEMES`) as a whole word right before its colon.
_KNOWN_SCHEME = rf"(?i:{_URI_SCHEMES})(?![A-Za-z0-9+.-])"

#: A URI token (``https://x.test``, ``custom://x``, ``xmpp:12345``,
#: ``XMPP:room``, ``mailto:team@example.test``), the one rule that tells a
#: value from a ``Label:``: a scheme, its rest right after its colon, that is
#: a ``://`` or a known scheme (:data:`_KNOWN_SCHEME`). Any other word is a
#: label's (``ID:12345``, ``Order Number:12345``, ``status:Cancelled``).
_URI = (
    r"(?<![\w.+-])(?:[A-Za-z][A-Za-z0-9+.-]*:(?=//)"
    rf"|{_KNOWN_SCHEME}:(?=[^\s:=]))"
)
_LABEL_SEP = r"[:=](?!//)"

#: A time (``10:30``, ``24:7``): never the end of a label.
_TIME = r"(?<![\w.])\d{1,2}[:=]\d{1,2}(?!\d)"

#: What each character of a label is not the start of: a URI or a time.
_IN_LABEL = rf"(?!{_URI}|{_TIME})"


def _label_ahead(in_label: str = _IN_LABEL) -> str:
    """:data:`_LABEL_AHEAD`, each of its characters not the start of what
    ``in_label`` refuses: up to 41 characters, as a label shown at the
    start of a line is read (``Discount (%)``, ``Weight (Mg) per shipment
    in bins (kg)``)."""
    return (
        rf"[^\S\n]*{_LIST_MARK}{in_label}[a-z](?:{in_label}[\w ()/%#.+-]){{0,40}}?"
        rf"[^\S\n]*{_LABEL_SEP}(?=\s|$|[^\W_])"
    )


#: A ``Label:`` beginning with a letter, its separator followed by a space,
#: the end of the line, a letter or a digit (``Dose: 5``, ``2. Dose: 5``,
#: ``Description:Ships Monday``, ``Order 2:12345``, ``order
#: status:Cancelled``), never a time (``24:7 Services``, ``call at 10:30``)
#: nor one holding a URI (:data:`_URI`: ``https://right.test``, ``contact
#: mailto:team@example.test``, ``Contact XMPP:room``).
_LABEL_AHEAD = _label_ahead()

#: A comma or semicolon that starts another field (``, Dose: 5``, ``; Status:
#: Active``, ``; order status:Cancelled``), not one inside a free-text value
#: (``Ships Monday; call first.``, ``Ships Monday; contact mailto:a@b.test``,
#: ``Ships Monday; Contact XMPP:room``). After a semicolon, one word alone
#: before its separator always starts a field (``; priority:High``, ``;
#: route:oral``), but for a URI scheme (``; sms:5550101``, ``; xmpp:room``)
#: or a ``://``; a longer clause starts one only where its last word is no
#: URI (``; Contact XMPP:room`` stays in the value).
_NEXT_FIELD = (
    rf"(?:;(?=[^\S\n]*(?!{_KNOWN_SCHEME}:)[A-Za-z][\w-]*[^\S\n]*{_LABEL_SEP}"
    rf"(?=[^\s:=]))|[,;](?={_LABEL_AHEAD}))"
)

#: A field value: up to the end of the line, a ``|``, or the next field.
_VALUE = rf"((?:[^\n\r|;,]|(?!{_NEXT_FIELD})[;,])*)"

#: Where one field on a line ends and the next begins, for a reader that
#: parts a line into its fields: a ``|`` before a ``Label:`` or ``Label =``
#: (:data:`_LABEL_AHEAD`), or a ``,`` or ``;`` that starts another field
#: (:data:`_NEXT_FIELD`): ``Weight (Mg): 5 | Tag: X, Weight (Mg): 9`` is
#: three fields, ``Notes: a | b``, ``Notes: Ships Monday; call at 10:30``
#: and ``Notes: Ships Monday; see https://example.test`` one each.
_FIELD_BREAK = re.compile(
    rf"[^\S\n]*(?:\|(?={_LABEL_AHEAD})|{_NEXT_FIELD})[^\S\n]*", re.I
)
