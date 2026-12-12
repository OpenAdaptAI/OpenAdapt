// Required effect predicates can check record cardinality or individual fields.
// Their count describes checks, never a count of fields or separate reads.
export function recordChecksLine(confirmed, total) {
    return `${confirmed} of ${total} record checks confirmed`
}
