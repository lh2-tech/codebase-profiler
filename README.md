# Codebase Profiler

Privacy-safe repository evidence extractor with a local browser UI. Analyses GitHub/GitLab organisations, Bitbucket Cloud workspaces, Azure DevOps organisations, AWS CodeCommit regions, folders of local Mercurial clones, or depot paths on a Perforce server, and produces a metadata-only archive (no source code in the output zip).

## Quick start (no Docker)

Launchers set up everything on first run (virtualenv, requirements, `scc`, and a pinned standalone Python 3.12 if 3.10+ is missing). They need `git`; `hg` / `p4` / `svn` are optional and only used by those tabs.

- macOS / Linux: `./run.sh` (macOS Finder: double-click `run.command`)
- Windows: double-click `run.bat` (installs Git and Python with winget when missing)

Then open [http://127.0.0.1:8766](http://127.0.0.1:8766). Credentials go in `tokens` (copy `tokens.example`) or are pasted in the UI. The launchers do **not** read `.env`; to change a local-clone folder set `DEFAULT_HG_REPOS_DIR`, `DEFAULT_P4_WORKSPACES_DIR` or `DEFAULT_SVN_WORKINGCOPIES_DIR` in the environment, e.g. `DEFAULT_HG_REPOS_DIR=/path ./run.sh`.

## Quick start (Docker)

1. Copy the token template into the `secrets/` folder and add your credentials:

```bash
mkdir -p secrets && cp tokens.example secrets/tokens && chmod 600 secrets/tokens
```

Do this **before** the first `docker compose up`. Docker mounts the whole `secrets/` folder rather than the single file: a single-file bind mount pins one inode, so a tokens file created or replaced after the container started leaves the container reading a dead reference and failing with `No such file or directory` even though the file is plainly there on your machine.

2. Optional: copy the environment template if you want to change the port or the mounted folders:

```bash
cp .env.example .env
```

Edit `.env` to point the folders below at your own data. They are optional and only matter for those tabs:

| `.env` variable | Default folder | Used by |
|-----------------|----------------|---------|
| `LOCAL_HG_REPOS_DIR` | `./hg-repos` | "Mercurial (local)" |
| `LOCAL_P4_WORKSPACES_DIR` | `./p4-workspaces` | "Perforce (server)" -> "Use workspaces I already have" (skips the download) |
| `LOCAL_SVN_WORKINGCOPIES_DIR` | `./svn-workingcopies` | "Subversion (URL)" -> "Use working copies I already have" (skips the export) |

All three are mounted read-only into the container; nothing in them is ever changed. In the UI always use the container paths (`/data/hg-repos`, ...), never the host path.

`.env` tips (especially on Windows): write the path unquoted, with forward slashes (`LOCAL_HG_REPOS_DIR=D:/work/hg`); the file must be named exactly `.env` and sit next to `docker-compose.yml`; after editing it run `docker compose up -d --force-recreate`; the drive must be shared in Docker Desktop. Check the result with `docker compose config | findstr hg-repos` (Windows) or `docker compose config | grep hg-repos`, and `docker compose exec codebase-profiler ls -a /data/hg-repos`.

3. Start the app:

```bash
docker compose up --build
```

4. Open [http://localhost:8766](http://localhost:8766)

A printable step-by-step guide for non-technical users is in [USER_GUIDE.pdf](USER_GUIDE.pdf).

That is the only command needed after `secrets/tokens` is configured.

## Token setup

Put one line per credential in `secrets/tokens` (`key=value`). The key name is what you type into the UI's token field, so it can be anything — but it must match exactly, or the run fails with `Missing '<name>' in tokens file`.

### GitLab

| | Required |
|---|---|
| Token type | **Classic** personal access token (`glpat-…`) |
| Scopes | `read_api` **and** `read_repository` |
| Role on the group | **Reporter** or higher |

Both scopes are needed and they do different jobs: `read_api` covers every metadata call (groups, projects, merge requests, members, languages), `read_repository` is what lets the container `git clone` over HTTPS. A token with only `read_api` discovers repositories and then fails at the clone step.

Reporter is the minimum useful role — Guest members can see that a private project exists but cannot read its code, so a Guest token produces empty or failed analyses.

> **Avoid fine-grained GitLab tokens.** They are scoped to *selected resources*, not just permission types, so a token can hold the right permission names and still be unable to reach a given group's projects. The tell is a `403` whose body mentions `insufficient_granular_scope` and names the permission it wants — switch to a classic PAT.

### GitHub

| | Required |
|---|---|
| Token type | Classic PAT |
| Scopes | `repo` (private repos + clone) and `read:org` (org and org-repo listing) |

`public_repo` instead of `repo` is enough if you only ever analyse public repositories. For a fine-grained GitHub token the equivalents are Repository → Contents (Read), Metadata (Read), Pull requests (Read), and Organization → Members (Read); classic tokens are still the simpler choice.

GitHub App auth is also supported via `--github-app` (see `tokens.example` for `github_app_id` / `github_app_pem`).

### Bitbucket Cloud

| | Required |
|---|---|
| Token type | Atlassian **scoped API token** (`ATATT…`), or a workspace / repository access token |
| Scopes | `read:repository:bitbucket` and `read:pullrequest:bitbucket` (for a workspace / repository access token: **Repositories: Read** and **Pull requests: Read**) |
| Email | The Atlassian account email, for scoped API tokens only. Not needed for access tokens |
| Workspace | The **slug** (the part after `bitbucket.org/`) — always required |
| Token-file keys | `bitbucket_token`, and `bitbucket_email` for scoped API tokens |

The tool only reads. Every metadata call is accepted with the `repository` and `pullrequest` scopes, and `git clone` needs `read:repository:bitbucket`. A token that also carries `read:project:bitbucket` / `read:workspace:bitbucket` works too; they are not required. The token's account (or the access token's workspace) must be able to see the repositories you want — a token that can reach a workspace but no repositories returns an empty listing rather than an error.

REST and git authenticate differently, and the tool handles both: REST uses `email:token` Basic auth (or a Bearer token when no email is set, as for access tokens), while `git clone` uses the literal username `x-token-auth`. A "You may not have access to this repository" clone error with a valid token usually means the wrong git username was used, not missing access. A `403` quoting `required` / `granted` scopes means authentication worked and only a scope is missing.

Bitbucket Cloud has no account-wide discovery (`/workspaces` is gone and `/repositories` without a workspace returns `410`), so there is no "analyse everything this token can access" option — name the workspace. The API exposes neither a language breakdown nor a contributor list, so those come from the clone (SCC and git authors). Bitbucket Server / Data Center is not supported.

### Azure DevOps

| | Required |
|---|---|
| Token type | Personal access token (PAT), sent over HTTP Basic (`base64(":" + PAT)`) |
| Scopes | **Code (Read)** (`vso.code`). Microsoft's docs list it as the only scope for the Repositories - List and Pull Requests - Get Pull Requests calls the tool makes, and `git clone` needs it too |
| Organisation | The name after `dev.azure.com/` (always required). `--azure-devops-project` optionally restricts to one project |
| Host | `dev.azure.com` by default. For Azure DevOps Server (on-prem) pass `--azure-devops-host host[:port][/collection]` (also `http://` for a plain-HTTP server). Without a path the collection URL is `https://<host>/<org>`. With a path (`server.corp/tfs/DefaultCollection`) the path **is** the collection: URLs are `https://server.corp/tfs/DefaultCollection/<project>/...` and `--azure-devops-org` is only a label in `org/project/repo` (use the collection name). Only letters, digits, `.`, `_`, `~` and `-` are allowed in path segments (no `@`, query, fragment or `%`); the same check applies in `clone_all_repos.py` and the UI |
| API version | `--azure-devops-api-version` (default `7.1`). 7.1 needs Azure DevOps Services or **Azure DevOps Server 2022.1+**; older servers need e.g. `6.0` (Server 2020) or `5.0` (Server 2019) |
| Token-file key | `azure_devops_token` (override with `--azure-devops-token-name`) |

The tool only reads. It never calls the Projects API, so *Project and Team (Read)* is not needed. The PAT's account must be able to see the repositories you want, and the PAT's organisation setting must not be limited to a different organisation.

Azure DevOps has no language or contributor API, so those come from the clone (SCC and git authors), as on Bitbucket. The API does report merged PRs: only `completed` PRs count; abandoned and active ones are excluded. PR tiers stay blank (the PR list has no file or review data). Disabled repositories are skipped; an empty repository (no default branch) is still cloned and reported with a blank `default_branch`. A repository is `org/project/repo`; project and repository names with spaces are URL-encoded in API and clone URLs. Throttling (`429`/`503` with `Retry-After`) uses the same backoff as GitHub and GitLab. Git cloning uses the PAT as the password of an HTTPS URL; the PAT is masked in logs and errors like the other platforms' tokens: the bare PAT and `base64(":" + PAT)` are registered by value at run start, so they are masked wherever they would appear. Every call sends `X-TFS-FedAuthRedirect: Suppress`; if a server still answers with an HTML sign-in page (bad, expired or under-scoped PAT) the repo or run fails with an authentication error. Repository and PR listings are deduplicated and a page cap raises an error instead of returning a truncated list. A resumed run reuses the host and api-version stored in `repos.json` (a flag on the command line wins). `clone_all_repos.py` deletes a clone whose `.git/config` could not be scrubbed of the PAT.

### AWS CodeCommit

| | Required |
|---|---|
| Credentials | An IAM user's access key (`aws_access_key_id` + `aws_secret_access_key`), plus `aws_session_token` for temporary credentials. Or leave them out and the standard AWS chain applies (`AWS_ACCESS_KEY_ID`, `AWS_PROFILE`, an instance or task role) |
| Region | Always required: `--codecommit-region`, `aws_region` in the tokens file, `EXTRACT_AWS_REGION`, or `AWS_REGION` (in that order) |
| Scope | One account and region per run: `--codecommit-all` is every repository there (the workspace equivalent); `--codecommit-repo NAME` picks some |
| Token-file keys | `aws_access_key_id`, `aws_secret_access_key`, `aws_session_token` (optional), `aws_region`; other names via `--aws-access-key-id-name`, `--aws-secret-access-key-name`, `--aws-session-token-name`, `--aws-region-name` |
| UI environment | `EXTRACT_AWS_ACCESS_KEY_ID`, `EXTRACT_AWS_SECRET_ACCESS_KEY`, `EXTRACT_AWS_SESSION_TOKEN`, `EXTRACT_AWS_REGION` (what the UI fields set for the run; they beat the tokens file) |

Use a dedicated IAM user with this read-only policy (the tool never writes):

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": [
      "codecommit:ListRepositories",
      "codecommit:BatchGetRepositories",
      "codecommit:GetRepository",
      "codecommit:GetBranch",
      "codecommit:ListPullRequests",
      "codecommit:GetPullRequest",
      "codecommit:GitPull"
    ],
    "Resource": "*"
  }]
}
```

`Resource` can be narrowed to specific repository ARNs (`arn:aws:codecommit:<region>:<account>:<repo>`), but `ListRepositories` needs `*`, so `--codecommit-all` cannot work with a narrowed policy. The tool also calls `sts:GetCallerIdentity` once per run to learn the account id; that call needs no IAM permission, so it is not in the policy. The account id is used only as an input to the repo identity (`source_key`, so two accounts with a same-named repository stay apart). It is **not** in any deliverable: `org` and `project_name` are `codecommit-<region>`, `full_name` is the repository name alone, `repo.json` / `repos.json` hold a whitelist of fields (name, default branch, created, last modified, region) and no ARN, account id, KMS key, description or clone URL, and AWS error messages are stripped of ARNs and account ids.

Cloning goes through `git-remote-codecommit` (`codecommit::<region>://<repo>`), installed by `requirements.txt` and in the Docker image; it must be on `PATH`. The AWS keys are handed to that one `git clone` process through its environment: our own command line and clone URL carry no credential, and nothing is written to `.git/config`. **Be aware of what the helper itself does:** it starts `git remote-http` with a signed https URL, so the access key id, the session token (if any) and a time-limited SigV4 signature are in that child process's argument list, visible in `ps` on the machine while a clone runs. The secret access key never appears there. Run the tool on a machine you trust with a read-only IAM user, as above. Credentials never reach the logs, errors, `summary.csv` or the archive (they are also masked by value; ARNs and account ids are stripped from AWS error messages). The API has no language or contributor data, so, as on Bitbucket, those come from the clone (SCC and git authors). Pull-request tiers stay blank. Repositories that are empty (no default branch) are cloned and counted like any other. Throttling is retried by botocore's adaptive retry mode (10 retries); one client is built per run and shared by all workers, so they share one rate limiter. A repository whose name is made only of dots (`.` or `..`) is skipped with a warning, because it cannot be used as a folder name safely.

**Credentials that expire.** STS session tokens (assume-role, `get-session-token`, SSO exports) last about an hour by default; a long run on them starts failing with an authentication error (`error_class` `auth`). For big accounts use long-term read-only keys (the IAM user above). Missing, partial, expired or SSO-less credentials (`NoCredentialsError`, `PartialCredentialsError`, SSO token errors, `ExpiredToken`) are reported as authentication errors.

**Docker and the UI.** In Docker, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN`, `AWS_REGION` and `AWS_DEFAULT_REGION` pass through from the host shell when set. To use a named profile, uncomment the read-only `~/.aws` mount in `docker-compose.yml`; the UI refuses to start a run only when `AWS_PROFILE` is set and no `~/.aws` credentials or config file is visible, and otherwise lets the run try (instance roles, ECS/EKS task roles and web-identity credentials cannot be detected beforehand and work). **SSO users:** export the credentials into the environment instead (`eval "$(aws configure export-credentials --format env)"`), or paste keys in the UI.

### OpenAI

`openai_key` is only read when LLM mode is enabled (`--llm`, or the checkbox in the UI). Leave it out entirely if you do not use that mode.

### Checking a token before a run

```bash
cd ~/DataLabs/codebase-profiler && TOKEN=$(grep '^YOUR_KEY_NAME=' secrets/tokens | cut -d= -f2-) && curl -s -o /dev/null -w '%{http_code}\n' -H "PRIVATE-TOKEN: $TOKEN" "https://gitlab.com/api/v4/groups/YOUR_GROUP/projects?include_subgroups=true&per_page=1"
```

`200` with a non-empty body is a working token. `403` names the missing permission in the response body. `200` with `[]` means GitLab found nothing to return — check that the account is a member of the group at Reporter or above, and that the projects actually live in the group you queried.

### Endpoints used

Useful when a security team asks what the token is actually allowed to touch. All calls are `GET`; the tool never writes.

- **GitLab** — `/groups`, `/groups/:id/projects`, `/projects`, `/projects/:id`, `/projects/:id/languages`, `/projects/:id/members/all`, `/projects/:id/merge_requests` (plus `/:iid`, `/notes`, `/changes`), and `git clone` over HTTPS
- **Bitbucket** — `/2.0/repositories/:workspace`, `/2.0/repositories/:workspace/:repo`, `/2.0/repositories/:workspace/:repo/pullrequests?state=MERGED`, and `git clone` over HTTPS
- **Azure DevOps** — `/{org}/_apis/git/repositories` (or `/{org}/{project}/_apis/git/repositories`), `/{org}/{project}/_apis/git/repositories/{repo}`, `/{org}/{project}/_apis/git/repositories/{id}/pullrequests?searchCriteria.status=completed` (all `api-version=7.1`), and `git clone` over HTTPS
- **AWS CodeCommit** — `ListRepositories`, `BatchGetRepositories`, `GetRepository`, `ListPullRequests` (status `CLOSED`), `GetPullRequest`, `sts:GetCallerIdentity`, and `git clone` through `git-remote-codecommit` (`GitPull`)
- **GitHub** — `/user`, `/user/orgs`, `/user/repos`, `/orgs/:org/repos`, `/repos/:full_name`, `/repos/:full_name/languages`, `/repos/:full_name/contributors`, `/repos/:owner/:name/pulls`, and `git clone` over HTTPS

## UI features

- **Run analysis** — starts the metadata extraction
- **Progress bar** — shows repository completion while a run is active, including failure classes (timeout, rate_limit, network, …)
- **Organisation / group discovery** — load orgs/groups the token belongs to
- **Bitbucket workspace** — enter a workspace slug and load its repositories (Bitbucket cannot list workspaces)
- **Azure DevOps organisation** — enter an organisation (and optionally a project) and load its repositories
- **AWS CodeCommit region** — enter the region (and the access key, or use the tokens file / AWS chain) and load its repositories
- **Accessible GitHub repositories** — load every repo the token can access (owner, collaborator, and org member), including direct invites outside org membership
- **Manual repository list** — paste `owner/repo` lines when discovery still misses a target
- **Repository selection** — optional picker to limit which repos/projects are processed, with a search box to filter long lists
- **Resume previous run** — continue an interrupted job from `job.json` / `summary.csv` without redoing completed repos
- **Automatic retry of failed repositories** — no button: repos that failed on a timeout, network or rate-limit error are retried at the end of every run, and the run only finishes after that (see [Clone timeouts and automatic retry](#clone-timeouts-and-automatic-retry))
- **Partial summary / archive download** — download `summary.csv` or a partial archive zip while a run is still in progress
- **Download summary / archive zip** — browser downloads for the completed (or partial) run
- **Duplicate commits (duplicate %)** — always on for runs of 2 or more repos, no checkbox; see [Duplicate commits](#duplicate-commits-duplicatescsv)

## Modes

### Hosted platform (GitHub / GitLab / Bitbucket / Azure DevOps / AWS CodeCommit)

- Put credentials in the host `secrets/tokens` file (mounted into the container automatically)
- In the UI, choose the token key name (for example `github-data-token`) — no path entry needed
- Repositories are cloned inside the container, analysed, then removed before the zip is written
- See [Token setup](#token-setup) for the exact scopes each platform needs
- Large orgs: prefer selecting a subset of repos if the platform run hits API rate limits
- CLI equivalent for direct-access repos:

```bash
python extract_org_raw_data.py --github-accessible --tokens-file tokens --github-token-name data-lh2-github-token
# or specific repos:
python extract_org_raw_data.py --github-repo owner/repo-one --github-repo owner/repo-two --tokens-file tokens
```

Bitbucket needs a workspace slug (pass `--bitbucket-email-name ""` for access tokens that have no email):

```bash
python extract_org_raw_data.py --bitbucket-workspace my-workspace --tokens-file tokens
python extract_org_raw_data.py --bitbucket-repo my-workspace/repo-one --tokens-file tokens
python clone_all_repos.py --bitbucket-workspace my-workspace   # clones into <repos-root>/bitbucket/<workspace>/
```

Azure DevOps needs an organisation (all repos across all projects), optionally narrowed to a project; `--azure-devops-repo org/project/repo` (repeatable) picks single repositories:

```bash
python extract_org_raw_data.py --azure-devops-org my-org --tokens-file tokens
python extract_org_raw_data.py --azure-devops-org my-org --azure-devops-project "My Project" --tokens-file tokens
python extract_org_raw_data.py --azure-devops-repo "my-org/My Project/repo-one" --tokens-file tokens
python extract_org_raw_data.py --azure-devops-org my-org --azure-devops-host tfs.example.com --azure-devops-token-name my_pat_key --tokens-file tokens   # Azure DevOps Server
python clone_all_repos.py --azure-devops-org my-org   # clones into <repos-root>/azure-devops/<org>/
```

AWS CodeCommit needs a region and covers one account per run (credentials as in [Token setup](#aws-codecommit)):

```bash
python extract_org_raw_data.py --codecommit-all --codecommit-region us-east-1 --tokens-file tokens
python extract_org_raw_data.py --codecommit-repo repo-one --codecommit-repo repo-two --codecommit-region us-east-1
python extract_org_raw_data.py --codecommit-all --codecommit-repo repo-one --codecommit-region us-east-1   # filter
python clone_all_repos.py --codecommit-region us-east-1   # clones into <repos-root>/codecommit/<region>/
```

**Measured branch.** For cloned repos (GitHub, GitLab, Bitbucket, Azure DevOps, CodeCommit) every git/LOC/language metric is read from the remote branch with the newest commit, not the platform default, and the choice is recorded in the `measured_branch` column (`default_branch` stays as the API reports it). Ties go to the default branch. Set `EXTRACT_USE_DEFAULT_BRANCH=1` to restore the old default-branch behaviour. Local-path targets (`--hg --local-repos-dir`) are measured as checked out, unless `EXTRACT_LOCAL_LATEST_BRANCH=1` is set: then the same newest-branch rule applies to them (a clone of an export uses its remote-tracking branches, a repo without a remote its own branches) and the repo's HEAD is moved to that branch, which is why it is opt-in. `commits_default_branch` then counts the default branch's own history. `EXTRACT_LOCAL_BRANCH_MAP=<file>` (JSON `{local repo directory name: branch}`, names case-insensitive) makes a local repo be measured on the branch the client named: it is checked out if it exists (own branch, else `origin/`), wins over the newest-branch rule, and is recorded in `measured_branch`. A missing branch, unreadable or malformed file falls back to the normal rule.

**Merged PRs.** When the platform API reports no merged PRs/MRs for a repository, the count falls back to git history: numbered markers (GitHub merges, Bitbucket "Merged in … (pull request #N)", GitLab "See merge request !N", Azure DevOps "Merged PR N: title" (merge or squash, told apart by the parent count) and its TFS/VSTS form "Merge pull request N from <branch> into <target>", `(#N)` squash commits) plus every other merge commit. Each record in `merged_prs_detected_from_git.json` says which `platform` its wording came from. Only the measured branch is scanned (the branch with the most recent commit, which the run checks out before measuring; see `measured_branch`), so merges made only on other branches are not counted.

### Repo identity columns

Eight columns are appended after the last duplicate column of `summary.csv` (computed by `repo_id.py`, spec v1; golden vectors in `repo_id_vectors.json`, tested by `test_repo_id.py`):

- `platform`, `host`: from the run's own settings (`github`/`--github-host`, `gitlab`/`--gitlab-host`, `bitbucket`/`bitbucket.org`, `azure-devops`/`--azure-devops-host`, `codecommit`/`git-codecommit.<region>.amazonaws.com`). Blank for local/offline runs and for hg/svn/p4/plastic; never guessed.
- `repo_uid`: `r1-` + 32 hex of the sorted root commits of the declared `default_branch` (never `measured_branch`). Blank when `uid_basis` is not `roots`.
- `source_key`: `s1-` + 32 hex of `host/path` (GitHub `owner/repo`, GitLab full namespace, Bitbucket `workspace/slug`, Azure DevOps `org/project/repo`, CodeCommit `<account id>/<repo>`, the one place the account id is used: it goes into the hash only). Built from host + full name, never from the tokenised clone URL. Blank without a platform host.
- `id_version` (`1`), `uid_basis` (`roots`, `shallow`, `empty` or `non-git`), `uid_branch` (the branch the roots were read from), `root_count`.

Ids are computed from the fresh clone before any checkout or branch selection. The same fields are written into `git/<slug>/git_stats.json`.

### PR-shape and code-structure columns

Aggregate-only columns added to `summary.csv` (implemented in `code_metrics.py`):

| Column | Meaning |
|--------|---------|
| `pr_rich_pct` | Merged PRs with a linked issue **and** a substantive human review comment (inline review comment, or a review/note body of 20+ words) |
| `pr_simple_pct` | 1-2 files changed, no human discussion (and not rich) |
| `pr_standard_pct` | 3-10 files changed (and not rich) |
| `pr_other_pct` | Everything else, so the four sum to 100 |
| `pr_tiers_classified` | PRs that had enough API data to classify |
| `function_count`, `class_count` | Named functions/methods and classes/interfaces/structs/enums/traits, via tree-sitter, production code only |
| `docstring_coverage_pct` | Functions with a docstring (Python) or adjacent doc comment (other languages) |
| `comment_docstring_ratio` | SCC comment lines / (comment + code) over the same production source files as `function_count` (tests, vendored/generated code, Markdown/JSON/YAML excluded); SCC counts docstrings as comments |
| `untested_files`, `untested_files_pct` | Heuristic: production files that no test imports (imports are parsed and resolved for Python, JS/TS, Java/Kotlin/Scala) and that have no same-named test in a mirrored directory (generic stems like `models`/`utils`/`index` need the directories to line up). Not coverage; other languages use name matching only |
| `structure_parse_gaps` | Languages whose tree-sitter grammar failed to load, e.g. `c_sharp:1109 files`. Blank when everything loaded. If skipped files are 5% or more of the parseable files, `function_count`, `class_count` and `docstring_coverage_pct` are left blank instead of publishing an undercount |

The Docker image pre-downloads every grammar at build time (and fails the build if one will not load); at run time a failed grammar load is retried 3 times.

PR tiers need the platform API: GitHub and GitLab only (GitLab adds one `closes_issues` call per MR). Bitbucket, Azure DevOps, CodeCommit, git-history-only and local runs leave them blank. Tiers are applied Rich > Simple > Standard. Per-PR tiers are written to `api/<repo>/pr_tiers.json`.

### Resume / retry (CLI)

Progress is written after every repository to `summary.csv` and `job.json` inside the run folder.

```bash
# Continue pending repos from an interrupted run
python extract_org_raw_data.py --resume outputs/raw-extracts/raw-extract-ORG-STAMP --tokens-file tokens

# Shorter clone timeout (default 300s) and fewer retries
python extract_org_raw_data.py --github-org MyOrg --tokens-file tokens \
  --clone-timeout 180 --clone-retries 1 --workers 4
```

### Clone timeouts and automatic retry

- **Clone attempts.** Each clone gets `--clone-timeout` seconds (default 300) and `--clone-retries` extra attempts (default 2, so 3 tries). If the last try ends in a timeout or network error, one final **extended** try runs with `--clone-extended-timeout` seconds (default 1200; `0` turns it off). If that fails too, the repo is recorded as failed and the run moves on. Not-found, permission and disk-full errors end at the first attempt.
- **Retry at the end of the run.** After all repos were processed, every repo that failed on a `timeout`, `network` or `rate_limit` error is processed again (`--end-retry-passes`, default 1; `0` turns it off), and the run only finishes, writes `summary.csv` and the zip after that. `not_found`, `auth` and unclassified errors are not retried. A resumed run also retries such failures it carried over. `--resume --retry-failed` still exists for the CLI to retry them at the start instead.

### Live logs

While a run is going, **Download live log** (next to *Download support logs*) saves the whole log of the current run as it is at that moment; the run keeps appending, so download again for a newer copy. *Download support logs* still bundles the log with the UI log for sending to support.

### Extra metrics for Mercurial and Perforce (`vcs_extra_metrics.csv`)

The summary columns are the same for every VCS so sheets stay comparable, but they hide things that matter
for non-Git history. Mercurial and Perforce runs therefore also write `vcs_extra_metrics.csv` (one row per
repo; the full detail is in `git/<repo>/vcs_extra.json`):

| Group | Columns | Why |
|-------|---------|-----|
| Change size | `median_lines_per_change`, `p90_…`, `max_lines_in_a_change`, `median_files_per_change`, `mega_changes_pct` | A Perforce changelist is not a Git commit; compare granularity before comparing commit counts |
| Content mix | `files`, `total_bytes`, `binary_files_pct`, `binary_bytes_pct`, `files_over_10mb`, `largest_file_bytes` | LOC says nothing about asset-heavy repos (game, CAD, media) |
| Activity | `commits_last_90d/365d`, `active_authors_90d/365d`, `active_months`, `longest_gap_days` | Alive or abandoned |
| Authorship | `top_author_share_pct`, `authors_for_80pct_of_commits` | Concentration / bus factor |
| Message quality | `generic_message_pct`, `review_tagged_pct` | Empty or default messages; review markers (`#review-123`, `Reviewed-by`, `r=`…) in the subject |
| Merges and branches | `merge_or_integration_commits/pct`, `branch_or_stream_count`, `has_subrepos`, `has_largefiles` | History shape |
| Branch copies (Perforce) | `branch_copy_pct`, `integration_sources` | Share of the path that was branched from another depot path, from Perforce's own integration records. Count such paths once, or their LOC and history are double-counted |

Mercurial `has_largefiles` flags repos whose big files are stored outside the history. `review_tagged_pct`
only sees the first line of the message, so it is a floor, not a review rate.

### Perforce (server)

The **Perforce (server)** tab reads depot paths from a Perforce (Helix Core) server with the `p4` CLI and produces the same summary columns, `git_stats.json` and `commits.jsonl` as Git runs. Enter the server (`P4PORT`), user and password or ticket, then **Load depots** to pick top-level folders (or paste `//depot/project` paths). Each depot path is one repository row; the image installs `p4`.

```bash
export P4_PASSWORD=...        # or P4_TICKET; never a CLI argument, never written to disk or the archive
python extract_org_raw_data.py --p4-port ssl:perforce.example.com:1666 --p4-user alice \
    --p4-path //depot/project --p4-path //depot/other               # needs `p4` on PATH
```

What the numbers mean for Perforce:

- **Commits** are the submitted changelists that touch the depot path; files outside the path are ignored. `local_merges` counts *integration* changelists (action `integrate` or `branch`) — Perforce has no pull requests, so `merged_prs` is blank — and, like a Git merge commit, they carry no file list so a branch copy does not look like thousands of authored lines.
- **Line counts.** `p4 describe` has no line counts for added or deleted files, so those come from `p4 print` for text files (binary files count 0/0). That is bounded by `P4_PRINT_LIMIT` files (default 50000) and `P4_PRINT_MAX_BYTES` per file (default 2 MiB); anything past the bound is reported in `commits_detail_meta.json`.
- **LOC, languages, tests** are measured on a scratch sync of the head revision (through a throw-away client that is deleted afterwards).
- **Duplicates.** Changelist numbers are server-local, so `duplicate_pct` is blank for Perforce.
- **Download vs. local workspace.** By default the head revision is downloaded into a scratch folder (deleted afterwards), which is slow on a big depot; the log says how many files and bytes it is about to fetch and reports progress every 20 s. If the files are already on this computer, point the run at them instead: UI -> "Where are the files measured from?" -> "Use workspaces I already have" (put them in `./p4-workspaces`, or `LOCAL_P4_WORKSPACES_DIR`), or on the command line `--p4-local-root ROOT` (looks for `ROOT/<path under the depot>`, then `ROOT/<depot>/<path>`) and `--p4-local-dir //depot/project=/some/folder` per path. Nothing is downloaded and nothing in your folders is changed or deleted; a path with no folder fails rather than quietly downloading. Run `p4 sync` first: the run compares file count and size with the server head (`workspace_check` in `p4_stats.json`) and warns when they differ by more than 2%, because a stale folder or untracked build output skews LOC, language and test metrics. History (changelists, authors, churn) always comes from the server.
- **Auth.** A password is exchanged for a ticket (`p4 login -p`); an `ssl:` server whose fingerprint is not yet trusted needs `P4_FINGERPRINT` (or `p4 trust` once) — it is never accepted automatically. The run is read-only.

### Subversion (URL)

The **Subversion (URL)** tab reads repository URLs (`http`, `https`, `svn`, `svn+ssh`, `file`) with the `svn` CLI and produces the same summary columns, `git_stats.json` and `commits.jsonl` as Git runs. The image installs `svn`; on the host you need it on `PATH`. **Load folders** lists the sub-folders of the URL (trunk, branches, one per project) to pick from; each URL is one repository row, and with none picked the URL itself is profiled.

```bash
SVN_PASSWORD=... python extract_org_raw_data.py --svn-url https://svn.example.com/repos/proj/trunk \
  --svn-user alice --output-dir outputs/raw-extracts
# already-updated working copies: add --svn-local-root ./svn-workingcopies  (folder = URL path with / as -, e.g. repos-proj-trunk)
```

- **Commits** are the revisions touching the URL; paths outside it are ignored. Authors are svn user names, with no email.
- **`local_merges`** (not `merged_prs`, which stays blank) counts revisions that copy a directory into the path (branch/tag creation) or change `svn:mergeinfo`; like a Git merge they carry no file list. Beyond the commit-detail cap only directory copies are recognised (a mergeinfo-only merge needs the revision's diff).
- **Line counts** come from `svn diff -c N`, which includes added and deleted files.
- **Export vs. working copy.** Default exports the head revision to a scratch folder (no `.svn`) that is deleted afterwards; `--svn-local-root` / `--svn-local-dir URL=DIR` measure an existing working copy in place (never changed, never a silent fallback to an export). The run compares it with the URL by revision and warns when it is behind or has local modifications; on a read-only mount `svn status` may be unable to run, and the check is then reported as not done.
- **Auth.** The password is given to `svn` on stdin with `--no-auth-cache`: not in argv, the process list, svn's cache, logs or the archive. URLs with `user:pass@` are refused. An untrusted HTTPS certificate fails with a message; set `SVN_TRUST_SERVER_CERT=1` only after verifying the server.
- **Duplicates.** Revision numbers are repository-local, so `duplicate_pct` is blank.
- **Verified** against real local `file://` repositories only; `http(s)`, `svn://` servers, authentication and certificate handling are untested.

### Plastic SCM (server)

The **Plastic SCM (server)** tab reads repositories from a Plastic SCM / Unity Version Control server with the `cm` CLI, producing the same summary columns, `git_stats.json` and `commits.jsonl`. `cm` must be on `PATH` on the host; it is **not** in the Docker image. Each repository is one row. `PLASTIC_PASSWORD` carries the password (never argv, repos.json or logs); without it your own configured `cm` client is used.

```bash
PLASTIC_PASSWORD=... python extract_org_raw_data.py --plastic-server plastic.example.com:8087 \
  --plastic-user alice --plastic-repo game --plastic-repo libs --output-dir outputs/raw-extracts
# already-updated workspaces, one folder per repo: add --plastic-local-root ./plastic-workspaces
```

- **Commits** are every changeset on every branch. `local_merges` counts changesets that are the destination of a merge link (`merged_prs` stays blank: there is no PR platform); like a Git merge they carry no file list.
- **Line counts** come from `cm diffmetrics` (modified files: changed+added / changed+deleted) and `cm cat` (added/removed text files), bounded by `PLASTIC_LINES_LIMIT` / `PLASTIC_CAT_MAX_BYTES`; see `commits_detail_meta.json`.
- **Download vs. local workspace.** Default downloads the main-branch head into a scratch workspace that is removed afterwards; `--plastic-local-root` / `--plastic-local-dir REPO=DIR` measure existing folders in place (never deleted, not compared with the server, never a silent fallback to download).
- **Duplicates.** Changeset ids are repository-local, so `duplicate_pct` is blank.
- **Auth caveat.** `cm configure` takes the password as an argument, so it is visible in the local process list for an instant; it is written only to a private temp `HOME` removed at the end.
- **Unverified.** Built from the CLI reference and tested against a stub `cm`, not a live server (see the test file header). Dates are read as UTC.

### Mercurial (local)

The **Mercurial (local)** tab analyses full Mercurial clones (folders containing `.hg`) with the same summary columns, `git_stats.json` and `commits.jsonl` as Git runs. Put them in `./hg-repos` (or set `LOCAL_HG_REPOS_DIR` in `.env`); the image installs `hg`. Runs are offline.

```bash
python extract_org_raw_data.py --hg --local-repos-dir ~/customer-hg-repos   # needs `hg` on PATH
```

How it differs from Git:

- **History scope.** Commits, authors, dates and merged PRs cover every visible changeset on all named branches (Git runs follow the checked-out branch only). Branch, head, tag and bookmark counts, merge-changeset count and commits per branch are in `git/<repo>/hg_stats.json`.
- **Working tree.** LOC, files, tests and structure metrics use the checked-out tree. A clone with no working tree (`hg clone -U`) is exported with `hg archive` from the newest open head into a scratch folder, measured, and deleted; `measured_branch` records that head's branch.
- **Churn.** `commits.jsonl` is parsed from one `hg log --git -p` stream. Merge changesets have no file list (as with `git log --numstat`); binary files count 0/0.
- **Merged PRs.** No platform API: numbered markers in messages (Bitbucket "pull request #N", `(#N)` squashes, GitLab/GitHub merge text from converted repos) plus every other merge changeset.
- **Not covered.** PR tiers (blank, as for other offline runs), `.hgsub` subrepos, largefiles/LFS content.

## Outputs

Results are written to `./outputs/raw-extracts/` on your computer (mounted into the container). Each run produces:

- `summary.csv` (+ `summary.xlsx` and `project_compiled.xlsx`, colour-coded, when `openpyxl` is installed; see [Flagged duplicates](#flagged-duplicates-and-the-colour-coded-workbooks))
- `duplicates.csv` — which repos of the run share commits (see [Duplicate commits](#duplicate-commits-duplicatescsv)); only when the comparison ran
- metadata JSON under `api/` and `git/`, including `git/<org__repo>/commit_hashes.txt.gz` (commit hashes only)
- a timestamped zip beside the run folder

```
summary.csv  duplicates.csv  job.json  manifest.json  repos.json
api/<org__repo>/    repo.json languages.json contributors.json merged_prs.json ...
git/<org__repo>/    git_stats.json commits.jsonl scc.json ... commit_hashes.txt.gz commit_loc.txt.gz pr_signals.json
logs/
```

### Duplicate commits (duplicates.csv)

For one run, the tool compares the **commit hashes** of the repos it processed and reports, per repo, how much of its history also exists in at least one *other* repo of the run: a copy, a fork, a mirror, a repo split off another.

- `commits(A)` is every hash reachable from any ref of repo A (`git rev-list --all`). It is complete: `EXTRACT_COMMIT_DETAIL_LIMIT` only trims `commits.jsonl`.
- `summary.csv` gets three columns, appended after all existing ones (three more follow for flagged repos, see [Flagged duplicates](#flagged-duplicates-and-the-colour-coded-workbooks)):

| Column | Meaning |
|---|---|
| `duplicate_pct` | 100 x commits of this repo that also exist in another repo of the run / commits of this repo, half-up to 1 decimal. `0.0` means compared and nothing shared |
| `duplicate_commits` | the numerator: how many of this repo's commits exist in at least one other repo (a commit held by three repos is counted once) |
| `duplicates_with` | the top 3 other repos as `name:pct_of_this_repo`, joined by `; `, by shared commits descending then name. `name` is the repo's full name as in `repos.json` |

  The three are **blank** (unknown, never 0) for a repo with no commits, a repo whose hashes could not be collected (failed repo, `git rev-list` error or timeout, a SHA-256 repository), and for every repo when fewer than two repos have commits. They are blank while the run is in progress and are filled once, at the end.
- `duplicates.csv` (run folder root, also in the zip): `repo_a,repo_b,shared_commits,pct_of_a,pct_of_b`, one row per unordered pair that shares at least one commit, sorted by `shared_commits` descending then `repo_a`, `repo_b` (`repo_a` sorts before `repo_b`). Header only when nothing is shared. A pair is two repos that share history; it does not say which one is the original.
- One log line closes the comparison: `Duplicate commits: N of M repos share commits with another repo (duplicates.csv)` (M = repos with commits that were compared) or `Duplicate commits: none found`.
- **On/off.** On by default when the run has 2 or more repos. `--no-dedup` (CLI only; the UI always compares) skips it: no `duplicates.csv`, no hash files, and the three columns stay in `summary.csv` but blank, so the column layout never changes. On `--resume` the same flag clears values written by an earlier run.
- **Resume.** The clone is deleted after each repo, so each repo's hashes are saved while it exists, in `git/<org__repo>/commit_hashes.txt.gz` (one 40-hex hash per line, sorted, gzip). The comparison runs once at the end over every repo of the run that has such a file, so `--resume` / `--retry-failed` produce the full result, not only the repos that were re-run. A repo that fails loses its hash file and is blank.
- **Privacy.** `commit_hashes.txt.gz` holds hashes and nothing else: no messages, authors, paths or content (`test_no_source_in_archive.py` asserts every line is 40 lowercase hex characters). A hash is not secret, but it does let someone who already has a repository check whether it is a copy of yours.
- **Limits and cost.** Memory is about 100 bytes per distinct commit hash across the whole run (an index of 20-byte keys), so 1M distinct commits is roughly 100 MB and 10M roughly 1 GB; the work is linear in the total number of commits, not quadratic in the number of repos. `rev-list --all` follows the existing `EXTRACT_GIT_LOG_TIMEOUT` and git hardening. Hosted-platform clones carry branches and tags, not PR/MR refs (`refs/pull/*`), so a commit that only exists in a PR is not counted. Two repos that independently made a commit with identical content, author, date and parent get the same hash and so count as sharing it. A corrupt `commit_hashes.txt.gz` makes the whole comparison fail: it is logged, the columns stay blank and `duplicates.csv` is not written.

### Flagged duplicates and the colour-coded workbooks

A repo is **flagged** when its `duplicate_pct` is *above* `DUPLICATE_THRESHOLD_PCT` (default `25`; set it in `.env`, docker-compose passes it through; a value that is not a number between 0 and 100 falls back to 25). Only flagged repos get the three extra columns, appended after `duplicates_with`; they are blank for every other repo:

| Column | Meaning |
|---|---|
| `duplicate_of` | the other repo that shares the most commits with this one (the full ranking stays in `duplicates_with` / `duplicates.csv`) |
| `duplicate_loc` | lines added (code files only, same extensions as the LOC metrics) by this repo's commits that at least one other repo also holds. Taken from `git/<repo>/commit_loc.txt.gz` (`<hash> <added lines>`, numbers only) |
| `duplicate_prs` | merged PRs/MRs whose merge or squash commit at least one other repo also holds |

PRs are found by their merge/squash commit in history (the same markers as the merged-PR fallback), so a PR rebased onto the branch without any marker is not seen. All duplicate numbers are commit-hash based: a copy whose history was rewritten (squashed import, `filter-repo`) shares no hashes and is not detected.

**Open source and vibe coded, per PR.** `open_source_loc_pct` and `vibe_code_signals` keep their repo-level value and now carry PR counts in the same cell, after a comma: `12.5,7` = repo value 12.5, 7 PRs affected. When at least one PR is more than 50% affected, `,>50%:N` follows (`12.5,7,>50%:2`). For `vibe_code_signals` the repo value is the LLM's JSON array, or `-` when the LLM is off (`-,3`). No PR counts means the PRs could not be analysed (time budget of 300 s per repo exceeded, or a git error).

- *Open source PR*: share of the PR's changed code lines (added + deleted, net diff of the merge) in files with the same strong open-source evidence as `open_source_loc_pct` (lockfile-backed dependency trees, OSS LICENSE subtrees, SPDX headers).
- *Vibe coded PR*: share of the PR's changed code lines in commits that carry an AI-tool signature: a `Co-Authored-By` / "Generated with" trailer naming Claude, Copilot, Cursor, Codex, Gemini, Aider, Devin or Windsurf, or a known AI agent as author/committer. A squash commit is all or nothing. This is evidence of tool use, **not** proof of authorship, and AI-written code without a signature is invisible. It is deliberately not an LLM judgement per PR (cost, and nothing to check it against).
- Affected = share above 0; more than half = share strictly above 50%.
- `git/<repo>/pr_signals.json` keeps numbers, PR numbers and each PR's merge/squash hash only (no paths, messages or authors).

**Workbooks** (a CSV cannot hold colours; both need `openpyxl`, both are in the zip):

- `summary.xlsx`, sheet `summary`: a flagged repo's `repo` cell and its six duplicate columns are orange; an `open_source_loc_pct` cell is blue and a `vibe_code_signals` cell green when at least one PR is more than 50% affected.
- `project_compiled.xlsx`, sheet `project compiled`: one row per repo (project, language, LOC, PRs, commits, contributors, the duplicate columns, open source, vibe coded). Every repo positive for **duplicate** (orange), **open source** (blue: repo share above 0 or any PR affected) or **vibe coded** (green: any LLM signal or any PR affected) has that signal's cells coloured; the `repo` cell takes one colour (duplicate, then open source, then vibe coded). Failed repos are never coloured. Column Z holds the colour key and, under it, "How to read the cells" (the `value,PRs affected,>50%:N` format, `-` for LLM off, blank vs `0` duplicate values).
- In both workbooks the headers of `open_source_loc_pct`, `vibe_code_signals` and the six duplicate columns carry a hover note with the column's full definition, so the sheets can be read without this README.

#### `merged_prs` and `local_merges` in `summary.csv`

| How the PRs were counted | `merged_prs` | `local_merges` |
|---|---|---|
| The hosting platform's API (GitHub, GitLab, Bitbucket, Azure DevOps, CodeCommit) | its count of merged PRs/MRs (`0` stays `0`) | column omitted |
| A run with no hosting platform (Mercurial, Perforce, SVN, Plastic) | blank: the platform was not asked | merge and squash commits (Perforce: integration changelists) |

A merge commit is not a pull request (a local `git merge` or `git pull` makes one too), so the two never share a column.
`summary.xlsx` cells starting with `= + - @` are stored as text.

Every git command run against a client repo disables repo-supplied hooks and `core.fsmonitor`, so a hook shipped in an
archive cannot execute. `--github-host` / `--gitlab-host` must be a bare host (`host[:port]`; GitLab also accepts
`http(s)://`), `http://` logs a cleartext warning, and credentials are dropped if an API redirect leaves the host.

### Compatibility with Squirrel

Squirrel (`stages.py`) reads `summary.csv` by header name (`loc`, `commits`, `merged_prs`) and may still pass `--no-for-check`.
`local_merges` sits right after `merged_prs` but only appears in runs with no hosting platform (it is omitted from the CSV/XLSX on GitHub, GitLab, Bitbucket, Azure DevOps and CodeCommit runs); an offline run leaves `merged_prs` blank (unknown) instead of putting the merge-commit
count there, so a reader that compares it with a delivery's PR metadata no longer counts merge commits as missing PRs.
`summary.csv` gains a `subgroup` column right after `org` (GitLab: the path between group and repo, e.g. `mobile-apps` or `a/b`; Bitbucket and Azure DevOps: the project name; GitHub: blank), so same-named repos in different subgroups keep separate rows. Squirrel reads by header name, so this does not affect it. Existing columns are otherwise untouched (the three duplicate columns are only appended at the end).

The for-check output (`for-check.csv`, the `for-check` sheet of `summary.xlsx`, per-repo `for_check.json`) was removed. `--no-for-check` and `--for-check-refs` are still accepted as deprecated no-ops, so existing callers keep working.

### Tamper evidence (always on)

Every run writes two kinds of tamper evidence; there is no switch to turn them off.

- `git/<repo>/integrity.json` — read from the repository while it still exists: the measured branch's HEAD commit and tree id, root commits, a digest of the ref tips, the `git fsck` result, merge / empty-commit / author-date counts and the PR-merge numbering. Anyone holding the repository can recompute these.
- `INTEGRITY.json` (run root) — SHA-256 of every output file, one chain digest over them, the SHA-256 of the profiler's own `*.py` files, the optional `--integrity-challenge` text, and an HMAC-SHA256 when `PROFILER_INTEGRITY_KEY` is set.

Check a run folder or zip with:

```bash
python integrity.py verify raw-extract-ORG-STAMP.zip --challenge TEXT --key KEY
```

It reports *problems* (edited, added or missing files, wrong key or challenge, summary rows that disagree with the per-repo files, a failed `git fsck`) and *flags* (history that looks generated: gapless PR numbers, many empty commits, one shared timestamp). A run proves consistency, not honesty: whoever holds the key can regenerate everything, so compare `head_commit` / `head_tree` with a repository you hold yourself.

## Local development (without Docker)

`./run.sh` / `run.bat` (see Quick start) do the setup below automatically. Manually:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
brew install scc   # or install scc another way
cp tokens.example tokens
python extract_org_raw_data.py --ui
```

## Requirements

- `git`
- `scc` (LOC / language metrics)
- Python 3.11+ (included in the Docker image)

## Security notes

- Never commit `secrets/`, `tokens`, `.env`, or `*.pem` files
- The UI binds to localhost on your machine via Docker port mapping (`8766:8766`)
- LLM mode sends bounded code excerpts to OpenAI; the API key is not stored in output archives

## Repository layout

| File | Purpose |
|------|---------|
| `extract_org_raw_data.py` | CLI extractor |
| `extract_ui.py` | Browser UI |
| `repo_id.py` | Repo identity (`repo_uid`, `source_key`, ...) shared with the other LH2 tools; do not edit here without updating the spec |
| `commit_dedup.py` | Commit-hash comparison between repos: hash files, duplicate % columns, `duplicates.csv` |
| `hg_metrics.py` | Mercurial history stats, per-changeset churn, working-tree export |
| `p4_metrics.py` | Perforce history stats, per-changelist churn, head-revision sync, local-workspace lookup and check |
| `svn_metrics.py` | Subversion history stats and working-copy metrics |
| `plastic_metrics.py` | Plastic SCM history stats and workspace metrics |
| `integrity.py` | Tamper-evidence hashes for the output archive |
| `highlight.py` | Duplicate-flag colouring for the workbooks |
| `run.sh`, `run.command`, `run.bat` | No-Docker launchers (macOS/Linux, macOS double-click, Windows) |
| `vcs_extra.py` | Extra Mercurial/Perforce metrics (`vcs_extra_metrics.csv`): change size, binary share, activity, authorship, message quality |
| `test_*.py` | Unit tests (`python -m unittest discover -p "test_*.py"`); the Mercurial and Perforce ones start a throw-away `hg` repo or local `p4d` and skip when the tool is missing |
| `p4-workspaces/`, `hg-repos/` | Default mount points for your own workspaces and clones (contents are git-ignored) |
| `count_merged_prs.py` | GitHub/GitLab API helpers |
| `summary_xlsx.py` | summary.xlsx writer (the `summary` sheet, highlighting) |
| `github_app_auth.py` | GitHub App authentication |
| `docker-compose.yml` | One-command startup |
| `Dockerfile` | Self-contained runtime image |
