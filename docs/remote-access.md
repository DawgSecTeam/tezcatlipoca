# Team VPN access

The scoring engine advertises each team's subnet and the scoreboard address through Headscale. Each team gets a run-scoped Headscale user and one expiring, reusable enrollment key; the user can reach its team subnet and the scoreboard on port 80. Use a Headscale v0.29 instance without pre-existing range enrollments; the pipeline writes the range portion of its file-mode ACL policy and preserves unmanaged grants and group definitions. Runtime and CLI contract: [Headscale environment facts](environment-facts.md#headscale).

## Enrollment and device removal

- Students copy their team's VPN command from the [student portal](portal.md), or an operator shares it from `remote-access/enrollment.md` in the run workspace. The command includes `--accept-routes` and is the same on every device. Both that file and `remote-access/keys.json` contain secrets and are written 0600. Set the enrollment window with `headscale.key_ttl`.
- To remove one device, identify its node ID with `headscale nodes list` on the control plane and use `headscale nodes delete -i <id> --force`. If the shared command was disclosed, expire its key with `headscale preauthkeys expire -i <key-id>`.
- `remote_access 0` in the Compfile opts out (`deploy_lib/phases/engine.py`). Deploy refuses subnets or a scoreboard host route already advertised by another router (`net/remote_access_ops.py`).
- Full-access membership comes from `full_access` in `tezcatlipoca-remote-access.json` on the Headscale host; managed team accounts receive separate explicit grants.

## Verification and teardown

The verifier (`verifier/remote_access.py`) checks that the router is enrolled, the team and scoreboard routes are serving, the engine has the team SNAT rules, and every team has its scoped grants and a reusable key with an active expiration. Test with two devices on the same team command: both reach their own boxes and the scoreboard, both are denied another team's subnet.

Teardown removes this run's grants and expires its reusable keys, then removes its router and team devices; the teardown journal leaves a failed Headscale step eligible for retry. The engine SNATs local teams' traffic to their gateway address; satellite teams' traffic is SNATed to the engine's management address and then to the gateway by the satellite jump, and the engine's remote-access units re-assert these rules on interface changes with a timer as fallback.
