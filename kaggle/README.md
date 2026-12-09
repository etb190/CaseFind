# Kaggle backend control

`CaseFindServer.ipynb` is the one-cell backend: finds `cases_all.db` under
`/kaggle/input`, clones this repo, starts Flask on :8001, opens a public tunnel
(ngrok if the token is valid, otherwise a token-free Cloudflare quick tunnel),
prints `PUBLIC URL`, then blocks to keep the session alive.

The notebook skips the cold `COUNT(*) FROM cases` at startup: on the 28 GB
database over the Kaggle input mount that single query added ~18 minutes.

`kernel-metadata.json` points at the existing Kaggle notebook, so pushing
updates that notebook and starts a batch run the API can monitor.

Concept search is retrieval-only by default: `CONCEPT_USE_NEMOTRON=0` skips the
NVIDIA reranking call and returns the candidate harvest directly. Set
`CONCEPT_USE_NEMOTRON=1` (plus `NVIDIA_API_KEY`) to restore AI reranking.

`DisableNemotron.ipynb` is a one-cell patch for an **already running** session.
Run it in the same kernel to replace `/api/features` and `/api/semantic` in
place, without restarting Flask or the ngrok tunnel. It is a compatibility
shim for app versions that predate the `CONCEPT_USE_NEMOTRON` flag.

## Commands

```powershell
$env:KAGGLE_API_TOKEN = "..."   # persisted as a user env var, new shells pick it up

kaggle kernels push   -p kaggle          # upload + start (API-controlled run)
kaggle kernels status elliotbolt/notebook483e1be283
kaggle kernels logs   elliotbolt/notebook483e1be283   # contains PUBLIC URL
kaggle kernels output elliotbolt/notebook483e1be283 -p out
kaggle kernels pull   elliotbolt/notebook483e1be283 -p kaggle   # sync source down
```

Notes:

- Runs started with `push` are visible to `status`/`logs`/`output`; runs started
  with the Kaggle UI Run button are not (the API returns 404 for them).
- The cell never returns, so a pushed run stays `running` until the session
  limit; there is no stop call, use the Kaggle UI to stop it.
- Only attach datasets through `dataset_sources`; the pushed run gets them
  mounted automatically.
