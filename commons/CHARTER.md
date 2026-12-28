# OpenAdapt Commons v1.0 Attribution Charter

Work merged into OpenAdapt Commons earns public credit. The same rules apply to students, professionals, and maintainers.

## What counts

A **merged receipt** is a signed JSON file in [`commons/receipts/`](receipts/) for a task, verifier, or verifier break that passed review and CI and was merged. Before merging, a maintainer adds the receipt to your pull request, signed with an Ed25519 key listed in [`KEYS.json`](receipts/KEYS.json). It records your GitHub handle, the task, the pull request, and the commit.

A **metamorphic verifier suite** changes a valid output in ways that should not affect the result, such as row order or number format, and confirms that the verifier still accepts it. It also confirms that the verifier still rejects planted mistakes. [Issue #3009](https://github.com/OpenAdaptAI/OpenAdapt/issues/3009) defines one.

## Credit

| Merged work | Credit |
| --- | --- |
| 1 receipt | Your handle on the [public results page](https://openadapt.ai/commons/results), linked to your pull request, and your name in the contributor list of the next dataset release and its DOI record |
| 3 or more receipts, **or** 1 metamorphic verifier suite and 2 tasks | All of the above, a Founding Cohort badge, and an invitation to co-author the community dataset report |

## Co-authorship

The community dataset report describes the merged Commons tasks, their verifiers, and how those verifiers were tested.

Meeting the threshold above earns an invitation, not automatic authorship. To be named as an author, you must also:

1. Help write or revise the report, or verify its data.
2. Read and approve the final version.
3. Agree to answer questions about the part you contributed.

If you decline, we name you in the acknowledgments unless you ask us not to.

## Rules

- **Shared work:** everyone listed in a `Co-authored-by:` line on the merged commit gets credit.
- **Reproductions:** reproducing someone else's task earns a receipt under your handle. The original author keeps theirs. See [Reproduction Swaps](../CONTRIBUTING.md#reproduction-swaps).
- **Splitting:** one task cut into several near-copies counts once.
- **Your name:** we use your GitHub handle unless you give us another name. You can ask us to change or remove it from the results page and future releases. A published DOI record may keep earlier versions.
- **Withdrawn receipts:** if a receipt turns out to be wrong, or the work was copied or contains private data, we remove it and explain why on its pull request.
- **Changes:** we change this charter by pull request. Credit you have already earned stays.

To dispute a credit decision, comment on the pull request or open an issue.
