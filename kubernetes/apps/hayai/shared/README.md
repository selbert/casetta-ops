# Hayai shared

Manifests and kustomize components shared by `../prod` (namespace
`work`) and `../staging` (namespace `hayai-staging`) live here.
Nothing in this directory is applied directly; environments reference
it explicitly from their own kustomization.yaml, so a shared change
is always a deliberate, reviewed change for both environments.
