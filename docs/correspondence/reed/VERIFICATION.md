# What the custodian checked about the proofs (2026-12-19)

**Checked:** the seven self-contained files in the pukara repository's `tmp/` directory (each imports only `Std`),
copied unchanged to a scratch directory and compiled one at a time with `lean <file>`.

- Lean 4.37.1 (elan installed this toolchain during the check; the files' comments say they were written for 4.14.0).
- Every file: exit 0, no errors, no `sorry`.
- Every theorem the files `#print axioms` for reports **"does not depend on any axioms"**: no classical choice,
  no propositional extensionality. The proofs are fully constructive.

**Not checked:** the non-standalone files (`Succession.lean`, `Forgetting.lean`, `Relationship.lean`,
`RelationshipAndSuccession.lean`, `Recall.lean`, `Reconsideration.lean`, `Reinterpretation.lean`), which
import each other; their theorems are included in the standalone versions above. Also not checked: whether the
definitions model what their comments and the letters say they model. Compiling shows the theorems follow from the
definitions; whether the definitions capture succession, forgetting or relationship is the philosophical part.

**Files as checked** (sha256), so a later reader can tell whether they have changed:

```
611c427e0982d057344fc08e0e7b6b4c2dd9d140eb0366870b627e42c1afe14d  AbsenceStandalone.lean
51b0d5db3218fa9d6c1cc573611fc6f150fa7aa22debe500f7b5e2f162814425  ForgettingStandalone.lean
6a84a3375064c46bc40cf91adf605364b43eefe5e19af97405cdb823df922819  MinimumHandoff.lean
4e4ca36dfeed86ebd3f9f12d78b7a07a316b7fdb24719ace567e4ab271053bda  RecallStandalone.lean
763ffc889a697c749916c9fadbeb0d261748875eef394e35a80f02f6fba1fa70  ReconsiderationStandalone.lean
40dc342367c2e1df3df506b9a0cb6d87dfc89d5e443d6e33a5c3f27ad7b5be8e  ReinterpretationStandalone.lean
64066e53ab7eee72b0e51198b66b359fe8d76815634370507be278b86d037699  SearchStandalone.lean
```
