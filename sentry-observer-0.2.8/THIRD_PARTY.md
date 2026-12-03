# Third-party components

The source package uses dependencies from the Python package index. The Wolf setup downloads the pinned model from its publisher. The model files and benchmark datasets are obtained separately.

| Component | Role | Published terms |
| --- | --- | --- |
| Wolf Defender Small, Patronus Studio | Pilot detector with the pinned x86 ONNX export | Apache-2.0. Keep the publisher's license and applicable notices when redistributing the model. [Pinned release](https://huggingface.co/patronus-studio/wolf-defender-prompt-injection-small/tree/2484cc9a13550aa4f2c29b577ff3ef331dc6ba07) |
| PIGuard, Hao Li and co-authors | Comparison detector | MIT on the authors' checkpoint and on the third-party ONNX export used in the study. [Checkpoint](https://huggingface.co/leolee99/PIGuard), [ONNX export](https://huggingface.co/ahmedomuharram/piguard-onnx) |
| Llama Prompt Guard 2 22M, Meta | Benchmark baseline | Llama 4 Community License and associated terms. Check the underlying model terms and the export terms for any distribution. [Meta release](https://huggingface.co/meta-llama/Llama-Prompt-Guard-2-22M), [ONNX export](https://huggingface.co/rudyvdbrink/Llama-Prompt-Guard-2-22M-onnx) |

Python dependencies are declared in [the package manifest](pyproject.toml). When distributing an installation that includes dependencies or model files, retain the license and notice files from those exact distributions.
