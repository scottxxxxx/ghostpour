# Proposal: linking one person's accounts across iOS, Android and Fire TV

Status: PROPOSAL ONLY. Nothing here is built. Whether and how to link accounts is Scott's call.

## Where things stand

Every sign-in is its own account. A GP account is one `users` row, keyed on `apple_sub`. Sign in with Apple writes Apple's `sub` there. Anonymous installs write `anonymous:<hash>`. Google and Amazon (dark until an app lists client ids) write `google:<sub>` and `amazon:<user_id>`, with `users.auth_provider` saying which one. So a person who signs in with Apple on an iPhone and with Google on an Android phone ends up with two accounts, two plans, two CQ memories and two usage histories. Nothing collides, and nothing connects.

The one join that exists today is the anonymous merge. `anonymous_token` on /auth/apple (and on the new provider routes) moves an anonymous account into a signed-in one through `anonymous_merge.merge_into`. That's the model to copy: it already handles plans (a paid plan moves only when the target has none, and two paid plans are a `plan_conflict` where each keeps its own), content tables, unlocks, and closing the source row.

## What linking has to answer

1. **Proof of both identities, at the same moment.** A link has to be made by someone holding a live session on the account being joined AND a fresh provider token for the new identity. Email matching is out: Google says not to key on email, Apple hides it behind relay addresses, and an email match would let anyone who controls a matching address take over an account.
2. **Which account survives.** The anonymous merge rule is that the account you're signing into wins. For linking, the natural rule is that the account you're signed in to (the session) wins, and the other account's rows move into it.
3. **Plans from two stores.** An App Store subscription and a Play subscription can't be merged or moved, because each store bills its own. If both are paid, the person is paying twice, so we'd surface it (as `plan_conflict` does today) and let them cancel one in its store. Entitlement would be the higher of the two while both are live.
4. **CQ memory.** CQ subjects are derived from the GP user id. Moving rows into the survivor leaves CQ's data under the closed id. This needs CQ's merge endpoint (CQ owns it) or a decision to leave memory per device.
5. **Un-linking and deletion.** Account deletion today removes one row. With links it has to say whether deleting from one app removes every linked identity. App Store rules require the user's data be deletable; per-app deletion already exists and needs a rule for linked rows.

## Two shapes to choose between

**A. Merge (one row survives).** Reuse `merge_into` almost unchanged. Linking Google into an Apple account moves everything to the Apple row and closes the Google row, then a new `user_identities(provider, subject, user_id)` table lets either sign-in find the survivor. Pros: one id everywhere, so CQ, usage and plans all read one row. Cons: it's irreversible, and two paid plans stay a conflict to show the user.

**B. Identity table (no rows move).** Add `user_identities` and point the second identity at the existing account from now on, leaving the old Google row's history where it is. Pros: no data moves, and unlinking is just deleting a row. Cons: history stays split, and a person who used both before linking sees half of it.

My lean is A, for the same reason the anonymous merge went that way: one id is what every downstream system (CQ, budgets, the dashboard) already assumes. B is the cheaper first step if linking is only wanted for new users.

## What GP would build (if approved)

- `POST /auth/link/{provider}`: the caller's GP access token plus a fresh provider token. It verifies both, refuses a target that is anonymous-closed or belongs to a different app's tier rules, and returns `{merge, plan_conflict, linked: [providers]}` so the client can compare the echo.
- `user_identities` table, additive. Sign-in looks there first, then falls back to `apple_sub`.
- No change to any existing sign-in path until a link exists.
- Tests: link both ways, a stale provider token refused, linking an identity that already belongs to another account (refused, never stolen), two paid plans, deletion.

## Decisions needed from Scott

1. Link at all, or keep accounts per platform?
2. Shape A (merge) or B (identity table)?
3. When both stores have a paid plan: surface it only, or also tell the person which one to cancel?
4. Does CQ memory merge (CQ's work) or stay per account?
5. Does deleting from one app delete every linked identity?
