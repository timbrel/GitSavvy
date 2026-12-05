# GitHub integration

GitSavvy provides some basic integration with GitHub.  More features are planned for future versions.  At present, both GitHub.com and GitHub enterprise are supported.


## Setup

When interacting with a public repository, no configuration is required.  However, if your repository is private, you will need to add an API key to the GitSavvy configuration.  To do so:

1. [Create a new API token.](https://github.com/settings/tokens/new).  `repo` and `public_repo` should be checked.
2. After submitting, copy the generated API key.
3. In the Sublime Menu, open `Preferences > Package Settings > GitSavvy > Settings - User`.
4. Add your key to the `api_tokens` object (you can find an example in `Preferences > Package Settings > GitSavvy > Settings`).
5. You can alternatively set the `GITHUB_TOKEN` environment variable. GitSavvy uses it as a fallback when no token is configured for `github.com` in `api_tokens`. GitHub Enterprise instances *require* a host-specific entry in `api_tokens`.


## CI status after pushing

After a successful push with GitSavvy, the status bar shows GitHub's check status of the pushed commit, the same aggregate GitHub shows next to a commit, including external CI.  While checks are running you see an animated `[◇]`; until GitHub reports any checks for the commit, nothing is shown, so a repository without CI stays quiet.  A success is acknowledged with `[CI: ok]` for a few seconds and then disappears; a failure shows `[CI: failed]` and then stays as `[red]` for that branch and commit.

GitSavvy also looks up the checks once whenever it sees that you moved to another commit of a branch which has an upstream and is not ahead of it, or checked out a commit directly (detached HEAD), e.g. after switching branches, after pulling, or when you open a repository.  These lookups are silent: there is no animation, and only a failure shows as `[red]`.  Nothing is looked up for unpushed commits on a branch, or during a rebase, merge, cherry-pick, revert, or bisect.

The branch dashboard shows the checks of every pushed local branch next to its upstream: `[ok]`, `[red]`, or `[pending]`, and nothing if a commit has no checks.  Every refresh of the dashboard looks them up again, with a single request for up to 50 branches, the most recently committed first.  A branch is considered pushed if it has an upstream which is not gone and it is not ahead of it.  These results also update the status bar.

The checks are looked up in the integrated remote (see below), so pushing to your fork reports the checks of the upstream repository for your commit.  Monitoring requires an API token as described above, and is skipped for non-GitHub hosts, mirrors, and pushes to multiple destinations.  GitHub Enterprise hosts must be listed in the `github_enterprise_hosts` setting.

Set `github_ci_status_in_status_bar` to `false` to turn this off, in the status bar and in the branch dashboard.  It is independent of `git_status_in_status_bar`.


## Choosing a remote

By default, GitSavvy will use the URL of `origin` to get its GitHub API URL.  If you would like to use a remote other than origin, run `github: set remote for integration` in the command palette.  You will be presented with a list of remotes.  Once one is selected, this remote will be used for all attempts at integration with GitHub.


## `github: create repo` / `github: create private repo`

These command palette commands create a public or private repository on GitHub.com under the authenticated user's account.  Both require an API token configured as described in Setup above, with permission to create repositories.

Enter the new repository's name, then choose a local remote name (defaulting to `origin`) and its HTTPS or SSH URL.  GitSavvy adds the remote to your local repository; it does not push any commits automatically.

## `github: create fork`

This command will create a fork of the current GitHub remote repo in the configured user.

## `github: add fork as remote`

Add a new remote from a list of repos on GitHub forking from the active repo.


## `open commit in the browser`

When looking at a commit, `[h]` will appear in the top right corner when that commit is also available on the upstream.

## `github: open file in browser`

This command is accessible via the command palette and `[h]` in the status dashboard.  It opens the file on the current branch's upstream if that upstream belongs to the selected remote.  This is the direct path for browsing a branch such as `main`; no history search is needed.

Without a suitable upstream, GitSavvy finds the nearest shared-history boundary with the selected remote's branches, then chooses a branch containing that boundary.  It prefers the default branch, even if that branch has moved on.  In a stack such as `feature → next → main`, it opens published `next` while that work is unmerged, and `main` once it is merged.  Among other containing branches, it prefers a tip exactly at the boundary, then sorts branch names alphabetically.  The URL opens the chosen branch's current published file, not the boundary's commit.  If there is no shared history, it falls back to the remote's default branch.

Local edits and unpushed commits do not prevent opening the published file.  GitSavvy uses locally known remote-tracking refs, reusing the status dashboard's branch snapshot when opening from there, so refresh or fetch first if they are out of date.

When opening with line selections (`preselect`), GitSavvy maps the selected lines to the published file, including shifts caused by local edits.  Changed lines land nearby; if the contents have no matching lines, it opens the file without a highlight.  Only a missing file prevents opening it.  When the URL uses a branch name, press `y` on GitHub to turn it into a permalink before sharing.

In a historical file view, `[h]` opens that exact revision and preserves the selected lines, using the historical filename even if the file was later renamed.  If the revision has not been pushed to the selected remote, GitSavvy reports it as unpublished rather than substituting another revision.

## `github: open repo`

This command will open a new browser window, displaying the landing page for the integrated GitHub remote.

## `github: open issues`

This command will open a new browser window, displaying the issues page for the integrated GitHub remote.



## `github: create pull request`

This command will create a pull request in the browser on the integrated GitHub remote repo.

## `github: review pull request`

When you create a local branch with an upstream on a new contributor remote,
GitSavvy configures that remote to fetch only the reviewed branch. Review a
second branch from the same fork and a normal fetch will update both. Existing
remotes you added yourself keep their fetch settings. Detached checkout does
not create a remote.

Deleting a local review branch in GitSavvy stops fetching its upstream once no
other local branch tracks it. GitSavvy removes the contributor remote when no
local branch refers to it and it isn't a configured push or integration target.
This only changes local refs and config; nothing is deleted on GitHub.

Only remotes marked `remote.<name>.gitsavvyreview = true` are managed this way.
Older remotes are left alone. To keep a review remote permanently, unset its
marker with `git config --unset remote.<name>.gitsavvyreview`.

To opt an **existing review-only fork** into this behavior, list every head
branch you still want to fetch, then mark the remote as disposable. For example:

```sh
git remote set-branches alice feature/one feature/two
git config --local remote.alice.gitsavvyreview true
```

This replaces the wildcard fetch rule. It doesn't delete remote-tracking refs
from earlier fetches; you can remove unwanted ones with `git branch -dr`.

This command will display all open pull requests for the integrated GitHub remote.  Once you have made a selection, you can either checkout the pull request as a detached HEAD, checkout the pull request as a local branch, create a branch but not check it out, view the diff of the pull request, or open the pull request in the browser.

### Local branch names for PRs

When you create a local review branch, GitSavvy suggests an editable name such as `pr/#2136-diff-split-view`. In the graph, place the cursor on `#2136` and press `o` to open the PR in your browser, or hover over `#2136` for a tooltip.

To change the suggestion, set `github_pr_branch_name_template` in your GitSavvy settings. The default is `pr/#{nr}-{branch}`. Keep `#{nr}` in custom templates so the graph recognizes the PR reference.

- `{nr}`: PR number, without the `#`.
- `{branch}`: source branch name. If unavailable, the default suggests `pr/#2136` without a trailing dash.
- `{user}`: PR author's GitHub login.
- `{shortuser}`: initials of a dot- or dash-separated login (`jane-doe` → `jd`); a login like `octocat` stays unchanged.

## `issues integration in commit view`

When writing a commit message, you can easily reference GitHub issues.  Type `#` followed by pressing the `Tab` key.  A pop-up will be shown with a list of the open issues for the repo.  If you'd like to reference issues from a separate repository, you can do so by typing `owner/repo#` and pressing `Tab`.  For example, to reference a GitSavvy issue you might type `divmain/GitSavvy#`, press `Tab`, and a list of GitSavvy issues will be displayed in the pop-up.

These are nice shortcuts to use with GitHub's `Closes #x` functionality, where issue `x` will be closed when the commit is merged into the `master` branch.

## `contributors integration in commit view`

If you'd like to reference or ping contributors to the repo you're working on, type `@` and then press `Tab`.  A list of contributor usernames will pop-up for your reference.
