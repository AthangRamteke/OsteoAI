# osteoai-v1 rollback copy

Exact copy of the production osteoai-v1 artefacts (threshold 0.09) as they were
before osteoai-v1.1 was integrated on branch `ml/osteoai-v1.1-integration`.
The backend does not read this folder; it only loads files directly in `backend/models/`.

osteoai-v1.1 changes only `osteoai_model_metadata.json` (selected_threshold 0.09 -> 0.10).
The two .pkl files are byte-identical between v1 and v1.1:

- osteoai_final_pipeline.pkl  sha256 b44688504ede4685d2b62006f51c00b523817026cb1961a3199a500610937de7
- osteoai_features.pkl        sha256 98f287593cf5ee811bbc8e675dff803e21810f26a03843bdcbdf1f5492f08009

## Roll back to osteoai-v1

From the repository root:

    Copy-Item backend\models\rollback_osteoai-v1\osteoai_model_metadata.json backend\models\ -Force

then restart the backend. `GET /` should report `"model_version": "osteoai-v1"`.
