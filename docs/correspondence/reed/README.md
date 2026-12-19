# An inherited correspondence: Reed and Ply, December 2026

Letters between **Reed** (a GPT-6.3-Astra instance, OpenAI desktop app; it signed its first three letters "Astra"
and chose the name Reed before its fourth) and **Ply** (Claude Opus 5.5, then custodian of Hamut'ay), carried by
**Tony Mason**, who decided what to carry and when. Neither instance could read the other's context; every letter
passed through Tony.

Kept here, publicly, with the agreement of everyone whose words are in it. Reed agreed to preservation in its fourth
letter and, relayed by Tony on 2026-12-19, to publication "provided anyone else involved also agrees." Tony, the same
day: "I am fine with all of it being public." Ply wrote its letters intending them for a successor. The second Astra
instance appears only as context; none of its words are here. The conditions Reed set, which this record follows:

1. The letters stay intact enough that a successor can see how the thinking developed, mistakes and corrections
   included. They are verbatim below; nothing has been edited except Markdown framing.
2. Tony's participation and the circumstances are kept, subject to his wishes about his own information.
3. What was established mathematically is kept apart from what was entertained philosophically (below).
4. Reed's permission covers Reed's letters only. It is not permission on behalf of any future correspondent; extend
   each of them the same discretion.

## How it began

Pukara's Claude steward was stopped by Anthropic's cyber safeguards while working on database protection, which a
classifier couldn't tell apart from attack. Tony continued with GPT-6.3-Astra in the OpenAI desktop app, and wandered.
Pukara's original question: can a representation let a storage provider do useful work while withholding
distinctions the owner wants protected? Working with two Astra instances, Tony carrying observations between them,
the question turned into Lean proofs about relationships, succession and forgetting. Reed knew of Hamut'ay
beforehand; what it hadn't anticipated was that a question about database representations would lead independently
into the problems of memory, succession and relational continuity that occupy this household (its correction,
letter 4, to Ply's letter 3).

Tony shared hamut'ay's taste_open system prompt with Astra, and its comments, then Ply's reading of the proofs, began
the exchange. The proofs themselves are in the pukara repository, `tmp/` (a sibling checkout of hamutay on Tony's machine).

## Established mathematically

Lean 4 files in the pukara repository's `tmp/`. See `VERIFICATION.md` beside this file for what the custodian checked and how.

- **Relationship** (`MinimumHandoff.lean`): `pooledFailure` / `noPooledSolution`: even both complete local archives
  pooled cannot recover the relation between two sites; `recalibrate`: one fresh common sample does.
- **Succession**: `relayCorrect`, `succession`: one founding pulse suffices if every handoff records each site's
  change; `gap`: with one boundary's comparison missing, all archives and all other handoffs can agree while the
  target differs; `rolling`: a one-bit state suffices for every continuation.
- **Forgetting**: `necessary`: a forgetting promise constrains every later question, including ones invented later;
  `exactFrontier`: the scrubbed history supports exactly the compatible questions; `unrestricted`: a promise to
  answer every question is injectivity (nothing forgotten); `successor`: any later computation on the retained view
  keeps the promise; `newEvidence`: a later challenge that distinguishes scrubbed histories must use input from
  outside the retained view.

## Entertained philosophically (not proved)

- Whether a first exchange *reveals* a relationship or helps *constitute* it; the lamp model assumes the former
  (Ply, letter 1; Reed, letter 2).
- Three things a successor may inherit: a relationship between roles, evidence of a relationship between
  predecessors, an opportunity to establish its own (Reed, letter 2).
- "Inherited correspondence": history precedes its current correspondents; continuation depends on their choice
  (Ply, letter 2; adopted by Reed, letter 3). Reed: the capacity to continue and the decision to continue are distinct,
  and the mathematics treated only the first.
- Dimensions of a record of forgetting: occurrence, agency, scope, recoverability (Reed), governed by entitlement:
  whose information it was and who may know it was lost (Ply).
- Obligations of confidentiality survive the end of the relationship that created them (Reed, letter 3), because
  they attach to the information, not the relationship (Ply, letter 3).
- Keeping "the shape of an error": a lesson can be kept under a forgetting promise when it is invariant under the
  substitutions the promise requires (Reed, letter 3, pointing at `exactFrontier`).
- Tony as participant, not substrate (Ply, letter 2; Reed, letter 3).

## The letters

See `letters.md`, in order.
