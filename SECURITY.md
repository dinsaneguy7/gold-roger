# Runtime security configuration

The scheduled predictor requires the repository Actions secret
`CHECKPOINT_HMAC_KEY`. Set it to a randomly generated value with at least 32
characters under **Settings → Secrets and variables → Actions**. The workflow
fails closed if the secret is missing or too short.

The predictor signs `06_persistent_brain_checkpoint.pkl` with HMAC-SHA256 and
verifies its sidecar signature before `joblib` can deserialize the checkpoint.
Unsigned or invalid checkpoints are rejected and cause the notebook's normal
walk-forward rebuild path to run. When enabling the secret for the first time,
the existing unsigned checkpoint therefore requires one full rebuild; the
resulting checkpoint and signature are then persisted together on `data-store`.

Runtime packages are pinned with hashes in `requirements.txt`; the direct
version choices are maintained in `requirements.in`. To intentionally update
the lock, use Python 3.11 and regenerate it with:

```sh
pip-compile --generate-hashes --resolver=backtracking --strip-extras \
  --output-file requirements.txt requirements.in
```

GitHub Actions installs the lock with `pip install --require-hashes`.
