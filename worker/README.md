# worker

The host-side half of an isolated build. A minimal Celery worker that runs
**one** Read the Docs build and then throws the instance away.

It's installed on a Packer-baked AMI and runs as a systemd service, one worker
process per EC2 instance in a `build-isolated*` ASG. The worker consumes its
ASG's queue (`RTD_BUILDS_QUEUE`, e.g. `build:isolated` for the `build-isolated`
ASG) and cancels that consumer as soon as its first
`run_build` task arrives, so it handles a single build and then the instance
is terminated.

It runs the builder in-process, which `docker exec`s each build command into the
build container. User code never runs on the host.

## What happens

1. **Receive.** `trigger_build` (in readthedocs.org) sends a `run_build` task
   with a `build_pk`, a 24h-scoped `build_api_key`, and some env vars. The
   worker asks the API to enable scale-in protection so the ASG won't kill the
   instance mid-build.

2. **Prepare.** Using the API key, fetch Build → Version → Project, sync
   the repo's tags/branches into the database, and resolve the memory and time
   limit.

3. **Run.** Start a `readthedocs/build:ubuntu-lts-latest` container and clone the
   repo in it. Once `.readthedocs.yaml` is read, replace it with a
   `readthedocs/build:<build.os>` container, which builds the docs. The checkout is
   shared between both through the docroot volume. If anything fails *before* the
   first container starts, the worker marks the build failed itself.

4. **Release.** When the task finishes — success or failure — ask the API to
   release scale-in protection and terminate the EC2 instance; web holds the AWS
   credentials, the instance has none. If the API can't be reached, the worker
   powers the host off instead. The ASG launches a fresh one to take its place.
