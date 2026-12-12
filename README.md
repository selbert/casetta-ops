# casetta-ops

GitOps repository for **casetta**, a personal home Kubernetes cluster.
Everything running on the cluster is declared here and reconciled by Flux:
merging to `main` deploys to the live cluster.

This repository started from
[onedr0p/cluster-template](https://github.com/onedr0p/cluster-template);
the `template/` directory is the leftover upstream scaffolding and is not
the source of truth for the running cluster.

## Cluster

| Layer | Choice |
| --- | --- |
| OS | [Talos Linux](https://www.talos.dev/) (immutable, API-managed) |
| Kubernetes | 4 nodes: 3 control-plane + 1 worker, all schedulable |
| GitOps | [Flux](https://fluxcd.io/) (flux-operator + flux-instance, syncing `kubernetes/apps` from this repo) |
| CNI | [Cilium](https://cilium.io/) |
| Ingress | [Envoy Gateway](https://gateway.envoyproxy.io/) (`envoy-internal` for LAN, `envoy-external` via Cloudflare Tunnel) |
| DNS | external-dns, k8s-gateway, unifi-dns |
| Certificates | cert-manager |
| Storage | Rook-Ceph (replicated), OpenEBS, snapshot-controller |
| Backup | VolSync + Kopia |
| Secrets | SOPS-encrypted secrets in Git, External Secrets (1Password) |
| Observability | kube-prometheus-stack, Grafana, Victoria Logs, fluent-bit, blackbox/snmp/smartctl exporters, unpoller, gatus |
| Upgrades | tuppr (Talos/Kubernetes), Renovate for everything else |

Node definitions live in [`talos/`](talos/) (`topf.yaml`); application
manifests live in [`kubernetes/apps/`](kubernetes/apps/), one directory
per namespace.

## Layout

```text
kubernetes/apps/
  <namespace>/
    namespace.yaml        # Namespace (prune disabled)
    kustomization.yaml    # lists the app ks.yaml files in this namespace
    <app>/
      ks.yaml             # Flux Kustomization for the app
      app/
        kustomization.yaml
        ocirepository.yaml  # Helm chart source (usually bjw-s app-template)
        helmrelease.yaml    # the app itself
kubernetes/components/    # shared kustomize components (alerts, sops, volsync)
talos/                    # node inventory and Talos configuration
bootstrap/                # one-time bootstrap (helmfile)
```

Most applications use the
[bjw-s-labs app-template](https://github.com/bjw-s-labs/helm-charts)
chart via an `OCIRepository` + `HelmRelease` pair, following the pattern
above. Copy an existing simple app (e.g. `kubernetes/apps/default/echo`)
when adding a new one.

## Namespaces

| Namespace | Contents |
| --- | --- |
| `default` | User applications: media stack (Plex, Sonarr, Radarr, Bazarr, Prowlarr, qBittorrent, SABnzbd, Seerr, Tautulli, …), Home Assistant + Mosquitto + zigbee + go2rtc, Atuin, TheLounge |
| `work` | Work tools (e.g. MMR, the e-invoice converter) |
| `network` | Envoy Gateway, Cloudflare Tunnel/DNS, k8s-gateway, unifi-dns |
| `observability` | Prometheus stack, Grafana, Victoria Logs, exporters, gatus |
| `kube-system` | Cilium, CoreDNS, metrics-server, reloader, spegel, descheduler, snapshot-controller |
| `flux-system` | Flux operator and instance |
| `cert-manager`, `external-secrets` | Certificate and secret management |
| `rook-ceph`, `openebs-system`, `volsync-system` | Storage and backup |
| `system-upgrade` | tuppr |

## Operations

- **Deploy:** merge to `main`. Flux reconciles `kubernetes/apps`
  (child Kustomizations get SOPS decryption and HelmRelease defaults
  injected by the flux-instance patches).
- **Dependencies:** [Renovate](https://www.mend.io/renovate) opens update
  PRs on a weekend schedule (Europe/Zurich) and automerges low-risk
  updates (patch/minor, Helm charts) after a soak period. Because Flux
  applies merges directly, an automerged bump reaches the cluster without
  a human gate — check the weekend PRs if something breaks on Monday.
- **Tooling:** [mise](https://mise.jdx.dev/) provides the CLI tools
  (`kubernetes/mise.toml`, `.mise/`).
- **Secrets:** never commit plaintext secrets. Use SOPS
  (`*.sops.yaml`, see `.sops.yaml`) or External Secrets.

## Security notes

- This is a **public repository describing a live home cluster**: LAN
  topology (node hostnames, IPs, MAC addresses in `talos/topf.yaml`) and
  the full application inventory are visible. Treat anything committed
  here as public.
- Node disks are currently **not encrypted** (`encryptDisk: false` in
  `talos/topf.yaml`) — relevant if a node is stolen or decommissioned.
- Only apps explicitly attached to `envoy-external` are reachable from
  the internet (via Cloudflare Tunnel). Everything else is LAN-only via
  `envoy-internal` or cluster-internal. Unauthenticated services must
  never be moved to the external gateway.
- Renovate automerge + Flux means dependency updates deploy themselves;
  the soak period and weekend schedule are the mitigation, not a review.
