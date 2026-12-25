# Rollback proof

Done on 25 Dec 2026 on the live app, https://fde-support-app.onrender.com.

## Runs

- Rollback workflow: https://github.com/marufrahmangit/markopolo-fde-support-agent/actions/runs/51782001596
- CI run again on `main` (commit `5753e3d`): https://github.com/marufrahmangit/markopolo-fde-support-agent/actions/runs/51770283921

## Deploy ids

| Step | Deploy id |
|---|---|
| Live before the rollback | `dep-dcn54sl6e07s73es0mjg` |
| Gone back to | `dep-dcn4r1ui0phs73enjk4g` |
| New deploy made by the rollback | `dep-dcn5n1tckfvc73csfh0g` |
| Live after CI ran again | `dep-dcn5sn56e07s73euc1og` |

## Log lines

Rollback, step "Roll back":

```
rolling back to dep-dcn4r1ui0phs73enjk4g as deploy dep-dcn5n1tckfvc73csfh0g
dep-dcn5n1tckfvc73csfh0g: update_in_progress
dep-dcn5n1tckfvc73csfh0g: live
```

CI, job `deploy`, step "Deploy this commit":

```
dep-dcn5sn56e07s73euc1og: build_in_progress
dep-dcn5sn56e07s73euc1og: update_in_progress
dep-dcn5sn56e07s73euc1og: live
```

## Health

`GET /health` returned 200 with `db: ok` after the rollback, and again after CI ran.
Both times it reported commit `5753e3d`: the deploy gone back to was built from the same commit,
so the deploy ids, not the commit, show that the rollback happened.
