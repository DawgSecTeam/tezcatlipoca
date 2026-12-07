# Team VPN access

The scoring engine advertises each team's subnet and the scoreboard address through Headscale.
Each team gets a run-scoped Headscale user and one expiring, reusable enrollment key.
The user can reach its team subnet and the scoreboard on port 80. Device registrations
remain separate under the shared team user.

Use a Headscale v0.29 instance without pre-existing range enrollments for rollout and
staging. The pipeline writes the range portion of its file-mode ACL policy and preserves
unmanaged grants and group definitions. See [Headscale environment facts](environment-facts.md#headscale)
for the runtime and CLI contract.

## Enrollment and device removal

- Students copy their team's VPN command from the [student portal](portal.md), or an
  operator shares that team's command from `remote-access/enrollment.md` in the run
  workspace. The command includes `--accept-routes` and is the same on every device.
  Both that file and `remote-access/keys.json` contain secrets and are written with mode
  `0600`. Set the enrollment window with `headscale.key_ttl`.
- To remove one device, identify its node ID with `headscale nodes list` on the control
  plane and use `headscale nodes delete -i <id> --force`. If the shared command was
  disclosed, expire its key with `headscale preauthkeys expire -i <key-id>`.
- `remote_access 0` in the Compfile opts out. Deploy refuses subnets or a scoreboard
  host route already advertised by another router.
- Full-access membership comes from `full_access` in
  `tezcatlipoca-remote-access.json` on the Headscale host. Managed team accounts receive
  separate explicit grants.

## Verification and teardown

The verifier checks that the router is enrolled, the team and scoreboard routes are
serving, the engine has the team SNAT rules, and every team has its scoped grants and
a reusable key with an active expiration. Use two devices on the same team command
to test reachability to its own boxes and the scoreboard, then confirm both devices
are denied access to another team's subnet.

Teardown removes this run's grants and expires its reusable keys, then removes its
router and team devices. Deleting the run's team users removes their keys. The teardown
journal leaves a failed Headscale step eligible for retry.

The engine SNATs traffic for local teams to their provider-specific gateway address.
Traffic for satellite teams is SNATed to the engine's management address and then
to the gateway by the satellite jump. The engine's remote-access units re-assert
these rules on interface changes, with a timer as fallback.
