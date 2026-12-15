# readthedocs-builder

A standalone Python runner that builds documentation without Django: `builder/` runs the build, `worker/` is the Celery task.
It is a uv workspace where `worker` depends on `builder`, so install with `uv sync`, not `uv pip install`.

```bash
tox -e builder                        # builder tests
tox -e worker                         # worker tests
tox -e pre-commit                     # linting and formatting checks
```
