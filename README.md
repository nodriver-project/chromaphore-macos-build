# chromaphore-macos-build

Builds the macOS (Apple Silicon) version of Chromaphore on free GitHub-hosted macOS runners.

The build follows the approach of ungoogled-chromium-macos: the Chromium build is split into a chain of jobs, each under GitHub's 6-hour limit, each handing its unfinished build to the next.

Part of the patch series is not public. It is stored here encrypted and is decrypted only inside a build, using a repository secret. The build state passed between jobs is encrypted the same way, and build logs do not print that source.
