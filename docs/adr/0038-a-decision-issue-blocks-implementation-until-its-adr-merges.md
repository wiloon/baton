---
status: accepted
---

# A decision issue blocks implementation until its ADR merges

ADR 0017 makes a new decision's ADR merge before the issue that rests on it gets `ready-for-agent`.
The owner therefore comes back after every ADR merge only to apply a label: #627 waited on the merge
of ADR PR #628 this way.

This amends ADR 0017's ordering rule. Every new decision gets a short **decision issue**, labelled
`decision`, before its ADR PR, and the ADR PR closes it (`Closes #N`). Each issue that rests on the
decision is marked *blocked by* the decision issue with GitHub's issue dependencies, and may get
`ready-for-agent` at once: the runner already skips an issue with an open blocker (#70) and starts
it on the first tick after the ADR merges and closes the decision issue. A decision issue is never
`ready-for-agent`. An ADR PR closed without merging leaves its decision issue open, so the work it
blocks keeps waiting for the owner.

The blocker is an issue, not the ADR PR, because GitHub's issue dependencies accept only issues. A
tracking issue per decision is the shape large projects use too, such as Kubernetes KEP tracking
issues ([kubernetes/enhancements](https://github.com/kubernetes/enhancements)) and Rust RFC
tracking issues ([RFC merge procedure](https://forge.rust-lang.org/lang/rfc-merge-procedure.html)).

Related: #629, #627, #628.
