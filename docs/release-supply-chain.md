# Release Supply Chain

Veto releases publish from `.github/workflows/release.yml`. npm accepts the workflow's short-lived OIDC credentials. PyPI still takes an API token.

## npm

For each public workspace package, configure npm Trusted Publishing with:

- Repository: `PlawIO/veto`
- Workflow filename: `release.yml`
- Allowed action: `npm publish`

The release workflow only runs from `refs/heads/master`, uses GitHub-hosted runners, checks that npm is new enough for Trusted Publishing, and sets npm provenance on publish. Keep package repository metadata aligned with the package directory so provenance points at the source that produced the package.

After Trusted Publishing succeeds, disallow traditional npm publish tokens for these packages and revoke old automation tokens.

## PyPI

The workflow builds the Python distribution locally, then publishes it through `pypa/gh-action-pypi-publish` with the API token in the `PYPI_TOKEN` secret. PyPI gets no attestations this way.

To replace the token, configure PyPI Trusted Publishing for the `veto` project against:

- Repository: `PlawIO/veto`
- Workflow filename: `release.yml`

Then remove `password` from both PyPI steps in the workflow, delete the secret, and forbid `PYPI_TOKEN` in `scripts/check-release-supply-chain.mjs` again.

## Local Gate

Run the release hardening check with:

```sh
pnpm check:release-supply-chain
```

Package install smoke tests run in CI and immediately before release publishing:

```sh
pnpm smoke:release-artifacts
```

The smoke test packs the public npm packages, installs the resulting tarballs into a clean project with lifecycle scripts disabled, imports the expected runtime surfaces, builds the Python wheel, installs it into a clean virtual environment, and imports the expected Python SDK surfaces.

Every GitHub Action in `.github/workflows` is pinned to a full commit SHA, with its version in a comment. To update one, change both.

The hardening check fails if actions that aren't pinned, npm publish tokens, `twine upload`, non-GitHub-hosted release runners, missing package provenance metadata, missing package smoke tests, or install-time npm lifecycle hooks are introduced.
