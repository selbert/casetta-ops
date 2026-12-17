# Hayai release pins

Hayai and Hayai metering deploy only explicit native release images:
`native-vX.Y.Z@sha256:<digest>`, never `latest`.

Renovate prepares one pin pull request per application as soon as a newer
native image is published. The custom regex manager in `.renovaterc.json5`
exists because the split `repository`/`tag` values are nested under the
app-template controller and are not extracted by the Flux manager.

Automation stops at preparation:

1. Thomas merges the Hayai/metering release manually.
2. The native image is published to GHCR.
3. Renovate opens the casetta pin PR with the new tag and exact digest.
4. Thomas reviews and merges the pin PR manually. Automerge is disabled.
5. After Flux reconciles, smoke-test the application and check the version.

Rollback is the previous `tag@digest` from git history or the pin PR diff.
Do not hand-edit the digest without verifying that the tag resolves to it in
GHCR; a mismatched tag/digest pair must fail review, not deploy silently.

Issue: selbert/hayai#397.
