import argparse
import json
from pathlib import Path

from huggingface_hub import snapshot_download
from clinical_data_mcp.retrieval import MODEL_REVISIONS


def prepare(directory):
    directory=Path(directory).resolve()
    directory.mkdir(parents=True,exist_ok=True)
    manifest={}
    for name,revision in MODEL_REVISIONS.items():
        snapshot_download(repo_id=f"ncbi/{name}",revision=revision,local_dir=directory/name,
                          allow_patterns=["*.json","*.txt","*.safetensors","pytorch_model.bin"])
        manifest[name]={"repo":f"ncbi/{name}","revision":revision}
    (directory/"manifest.json").write_text(json.dumps(manifest,indent=2)+"\n")
    print(f"Models ready in {directory}")


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--output",default="data/retrieval_models")
    prepare(parser.parse_args().output)
