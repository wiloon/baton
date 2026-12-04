## Splitting

Answer `SPEC: split` only when you would otherwise accept the spec and the issue is too large for one reviewable PR. Don't count lines; judge whether it is one reviewable change. An issue that can't be cut as below is not split: say why in the review (it may still be hard or high-risk, which is another matter). A different vendor reviews the split before anything is created.

Put the plan in your final message as a fenced block tagged `baton-split` holding JSON: a list of 2 to 5 pieces, each an object with these keys:

- `id`: a short unique string; `title` and `scope`: non-empty strings.
- `acceptance`: a non-empty list of lines copied word for word from the parent's `## Acceptance`. Every line of the parent goes in exactly one piece, and no other line may appear.
- `touches`: a non-empty list of paths, the piece's `## Touches`.
- `depends_on`: a list of sibling ids, empty when the piece can start now. Never the piece itself, and no cycles.

Each piece must merge and be verified on its own and meet at least one acceptance item of the parent through the production code path. Prefer cuts that can run concurrently with disjoint `touches`; where order matters, say so in `depends_on`. The runner derives which pieces are parallel-safe; don't write that. The runner refuses a plan that breaks these rules and sends the problems back as `decidable` points.

