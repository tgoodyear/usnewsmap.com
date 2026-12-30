#!/usr/bin/env bash
# Study 5 rentals. --step guard-val|new2b|train8|surya6|export2b|deploy2b|surya6c|test8; run on the node with GPU_STUDY_ROOT set (sweep also needs GPU_CT, the GPU client container's id).
set -uo pipefail
W=${GPU_STUDY_ROOT:?}; cd "$W" || exit 1
TRAIN=ghcr.io/tgoodyear/usnm-boinc-worker@sha256:960ba48cb33e6c164764246bba2c9aded7d791b48a6aed49f39c3a95acff3ee1
STEP=""; ADAPTER=""; PART=${PART:-}; START=${START:-}
while [ $# -gt 0 ]; do case "$1" in --step) STEP=$2; shift 2;; --adapter) ADAPTER=$2; shift 2;; *) exit 2;; esac; done
case "$STEP" in
  guard-val) P=push/s5-val; rm -rf "$P"; mkdir -p "$P"; ln -s "$PWD/lora/images" "$P/images"
    jq -c 'select(.id|startswith("pub-nzz") or startswith("pub-newseye-nlf-fi"))|.' lora/validation.jsonl >"$P/validation.jsonl"
    cp scripts/jobs/lora_infer.py "$P/"; rm -rf "$P/images"; mkdir -p "$P/images"; for d in nzz newseye-nlf-fi; do ln -s "$PWD/lora/images/$d" "$P/images/$d"; done
    scripts/rent.sh --study s5val --image "$TRAIN" --gpu "RTX 3060" --min-gpu-ram-mb 11000 --max-dph 0.12 --max-hours 6 --cap-dollars 2 --disk 30 --push-dir "$P" --job scripts/jobs/guard-validation.sh --out results/s5-val;;
  new2b) P=push/s5-new; rm -rf "$P"; mkdir -p "$P"; ln -s "$PWD/s5sets/images" "$P/images"
    cat s5sets/bln.jsonl s5sets/dta.jsonl | jq -c '{id,image:(if .source=="bln600" then "images/bln/"+(.file|sub("images/";"")) else .file end)}' >"$P/new.jsonl"
    cp scripts/jobs/lora_infer.py results/s2-1/adapter-r8-s1000.safetensors "$P/"
    scripts/rent.sh --study s5new --image "$TRAIN" --gpu "RTX 3060" --min-gpu-ram-mb 11000 --max-dph 0.12 --max-hours 4 --cap-dollars 2 --disk 30 --push-dir "$P" --job scripts/jobs/lora-new.sh --out results/s5-new;;
  surya6) P=push/s6; rm -rf "$P"; mkdir -p "$P/pages" "$P/c"; cp scripts/jobs/surya_read.py "$P/"
    B=bench-v1.0.0/usnm-ocr-bench-v1.0.0; C=bench-v1.1.0/usnm-ocr-bench-v1.1.0; N=/tank/usnm-dev/gpu-studies/data/conv/nzz
    for f in op-100 rz-100; do jq -r .image refs/$f.jsonl | while read -r i; do ln -s "$PWD/$B/$i" "$P/c/"; done; done
    jq -r .image refs/ml-52.jsonl | while read -r i; do ln -s "$PWD/$C/$i" "$P/c/"; done
    jq -r .image refs/nzz-360.jsonl | while read -r i; do ln -s "$N/$i" "$P/c/"; done
    cat refs/op-100.jsonl refs/rz-100.jsonl refs/ml-52.jsonl refs/nzz-360.jsonl | jq -r '[.id,("c/"+(.image|sub("images/";"")))]|@tsv' >"$P/list.tsv"
    while IFS=$'\t' read -r i r; do ln -s /tank/usnm-dev/gpu-studies/pilot/work/pages/$i.jpg "$P/pages/"; echo -e "$i\tpages/$i.jpg"; done <samples/order-pages.tsv >"$P/pages.tsv"
    printf 'list.tsv\tline\tsurya-line\npages.tsv\twhole\tsurya-whole\npages.tsv\tcapped\tsurya-capped\n' >"$P/runs.tsv"
    scripts/rent.sh --study s6 --image ghcr.io/tgoodyear/usnm-boinc-worker@sha256:bccf7cba49878481d394f94f9ca313787d8f28886e369009ae4cfe94859fb494 --gpu "RTX 3060" --min-gpu-ram-mb 11000 --max-dph 0.12 --max-hours 6 --cap-dollars 2 --disk 30 --push-dir "$P" --job scripts/jobs/surya6.sh --out results/s6;;
  export2b) P=push/s5-x2; rm -rf "$P"; mkdir -p "$P"; cp scripts/jobs/merge_lora.py results/s2-1/adapter-r8-s1000.safetensors "$P/"
    printf 'NAME=qwen2b-lora\nADAPTER=adapter-r8-s1000.safetensors\nQUANT=Q8_0\nBASEREPO=\nBASEREV=\n' >"$P/export.env"
    IDLE_MIN=40 scripts/rent.sh --study s5x2 --image "$TRAIN" --gpu "RTX 3060" --min-gpu-ram-mb 11000 --max-dph 0.12 --max-hours 2 --cap-dollars 2 --disk 40 --push-dir "$P" --job scripts/jobs/export-gguf.sh --max-file-mb 6000 --out results/s5-x2;;
  deploy2b) P=push/s5-d2; rm -rf "$P"; mkdir -p "$P/images"; ln -s "$PWD/lora/images/bench" "$P/images/bench"; ln -s "$PWD/s5sets/images/bln" "$P/images/bln"; ln -s "$PWD/s5sets/images/dta" "$P/images/dta"
    { jq -r '[.id,.image]|@tsv' lora/test.jsonl; cat s5sets/bln.jsonl s5sets/dta.jsonl | jq -r '[.id,(if .source=="bln600" then "images/bln/"+(.file|sub("images/";"")) else .file end)]|@tsv'; } >"$P/list.tsv"
    cp scripts/jobs/qwen.sh results/s5-x2/qwen2b-lora-Q8_0.gguf "$P/"
    printf 'stock2b\tQwen3-VL-2B-Instruct-Q8_0.gguf\tmmproj-Qwen3-VL-2B-Instruct-Q8_0.gguf\nlora2b\t/work/in/qwen2b-lora-Q8_0.gguf\tmmproj-Qwen3-VL-2B-Instruct-Q8_0.gguf\n' >"$P/models.tsv"
    scripts/rent.sh --study s5d2 --image ghcr.io/tgoodyear/usnm-boinc-worker@sha256:9a5a78347ee3efa4df3eb03531dc8e356c5c45af67affe862fae4b1993a15d5e --gpu "RTX 3060" --min-gpu-ram-mb 11000 --max-dph 0.12 --max-hours 7 --cap-dollars 2 --disk 30 --push-dir "$P" --job scripts/jobs/deploy.sh --out results/s5-d2;;
  surya6c) P=push/s6c; rm -rf "$P"; mkdir -p "$P"; cp scripts/jobs/surya_read.py repo/boinc/apps/surya/run.py "$P/"
    while IFS=$'\t' read -r i r; do printf '%s %s\t%s\n' "$(printf 'gpu-studies-202611:surya-native:%s' "$i" | sha256sum | cut -d' ' -f1)" "$i" "$r"; done <push/s6/list.tsv | LC_ALL=C sort | head -50 | cut -d' ' -f2- >"$P/list.tsv"
    mkdir -p "$P/c"; cut -f2 "$P/list.tsv" | while read -r r; do ln -s "$(readlink -f "push/s6/$r")" "$P/c/"; done
    IDLE_MIN=25 scripts/rent.sh --study s6c --image vllm/vllm-openai:v0.20.1 --gpu "RTX 3060" --min-gpu-ram-mb 11000 --max-dph 0.12 --max-hours 2 --cap-dollars 1 --disk 50 --push-dir "$P" --job scripts/jobs/surya-native.sh --out results/s6c;;
  test8) P=push/s5-t82; rm -rf "$P"; mkdir -p "$P/images"; ln -s "$PWD/lora/images/bench" "$P/images/bench"; ln -s "$PWD/s5sets/images/bln" "$P/images/bln"; ln -s "$PWD/s5sets/images/dta" "$P/images/dta"
    { cat lora/test.jsonl; cat s5sets/bln.jsonl s5sets/dta.jsonl | jq -c '{id,image:(if .source=="bln600" then "images/bln/"+(.file|sub("images/";"")) else .file end)}'; } >"$P/all.jsonl"
    cp scripts/jobs/lora_infer.py analysis/s5/guard.txt results/s5-t8/base-revision.txt results/s5-t8/$ADAPTER "$P/"; echo "$ADAPTER" >"$P/selected.txt"
    scripts/rent.sh --study s5t82 --image "$TRAIN" --gpu "RTX 3090" --max-hours 10 --cap-dollars 4 --disk 70 --push-dir "$P" --job scripts/jobs/lora8b-2.sh --out results/s5-t82;;
  deploy2bln) P=push/s5-d2b; rm -rf "$P"; mkdir -p "$P/images/bln"; ln -s ${GPU_STUDY_DEV:-/tank/usnm-dev/gpu-studies}/data/blnpng/png/* "$P/images/bln/"
    jq -r '[.id,("images/bln/"+(.file|sub("images/";"")|sub("\\.[a-z]+$";".png")))]|@tsv' s5sets/bln.jsonl >"$P/list.tsv"
    cp scripts/jobs/qwen.sh results/s5-x2/qwen2b-lora-Q8_0.gguf "$P/"
    printf 'stock2b\tQwen3-VL-2B-Instruct-Q8_0.gguf\tmmproj-Qwen3-VL-2B-Instruct-Q8_0.gguf\nlora2b\t/work/in/qwen2b-lora-Q8_0.gguf\tmmproj-Qwen3-VL-2B-Instruct-Q8_0.gguf\n' >"$P/models.tsv"
    scripts/rent.sh --study s5d2b --image ghcr.io/tgoodyear/usnm-boinc-worker@sha256:9a5a78347ee3efa4df3eb03531dc8e356c5c45af67affe862fae4b1993a15d5e --gpu "RTX 3060" --min-gpu-ram-mb 11000 --max-dph 0.12 --max-hours 4 --cap-dollars 1 --disk 30 --push-dir "$P" --job scripts/jobs/deploy.sh --out results/s5-d2b;;
  new2b-rest) P=push/s5-new; jq -r .id results/s5-new/new-adapter.jsonl >/tmp/nd; jq -c --rawfile d /tmp/nd '($d|split("\n")) as $x|select(.id as $i|$x|index($i)|not)' "$P/new.jsonl" >/tmp/nr; mv /tmp/nr "$P/new.jsonl"
    sed 's/^python .*new-baseline.*$//' scripts/jobs/lora-new.sh >/tmp/lora-rest.sh
    scripts/rent.sh --study s5new2 --image "$TRAIN" --gpu "RTX 3060" --min-gpu-ram-mb 11000 --max-dph 0.12 --max-hours 4 --cap-dollars 1 --disk 30 --push-dir "$P" --job /tmp/lora-rest.sh --out results/s5-new2;;
  export8) REV=$(cat results/s5-t8/base-revision.txt) || exit 6
    if ! [[ $REV =~ ^[0-9a-f]{40}$ ]] ||
      ! { printf '%s\n' "$REV" | cmp -s results/s5-t8/base-revision.txt - || printf '%s' "$REV" | cmp -s results/s5-t8/base-revision.txt -; }; then
      echo "invalid base revision" >&2; exit 6
    fi
    P=push/s5-x8; rm -rf "$P"; mkdir -p "$P"; cp scripts/jobs/merge_lora.py "results/s5-t8/$ADAPTER" "$P/"
    printf 'NAME=qwen8b-lora\nADAPTER=%s\nQUANT=Q4_K_M\nBASEREPO=Qwen/Qwen3-VL-8B-Instruct\nBASEREV=%s\n' "$ADAPTER" "$REV" >"$P/export.env"
    IDLE_MIN=60 scripts/rent.sh --study s5x8 --image "$TRAIN" --gpu "RTX 3060" --min-gpu-ram-mb 11000 --max-dph 0.12 --max-hours 3 --cap-dollars 2 --disk 80 --push-dir "$P" --job scripts/jobs/export-gguf.sh --max-file-mb 9000 --out results/s5-x8;;
  deploy8) P=push/s5-d8; rm -rf "$P"; mkdir -p "$P/images/bln"; ln -s "$PWD/lora/images/bench" "$P/images/bench"; ln -s "$PWD/s5sets/images/dta" "$P/images/dta"; ln -s ${GPU_STUDY_DEV:-/tank/usnm-dev/gpu-studies}/data/blnpng/png/* "$P/images/bln/"
    { jq -r '[.id,.image]|@tsv' lora/test.jsonl; jq -r '[.id,("images/bln/"+(.file|sub("images/";"")|sub("\\.[a-z]+$";".png")))]|@tsv' s5sets/bln.jsonl; jq -r '[.id,.file]|@tsv' s5sets/dta.jsonl; } >"$P/list.tsv"
    cp scripts/jobs/qwen.sh results/s5-x8/qwen8b-lora-Q4_K_M.gguf "$P/"
    printf 'stock8b\tQwen3VL-8B-Instruct-Q4_K_M.gguf\tmmproj-Qwen3VL-8B-Instruct-Q8_0.gguf\nlora8b\t/work/in/qwen8b-lora-Q4_K_M.gguf\tmmproj-Qwen3VL-8B-Instruct-Q8_0.gguf\n' >"$P/models.tsv"
    scripts/rent.sh --study s5d8 --image ghcr.io/tgoodyear/usnm-boinc-worker@sha256:6676d88226f050c63ad821c220aacd1205ac9f35c964c02dbdca8b93b031193e --gpu "RTX 3060" --min-gpu-ram-mb 11000 --max-dph 0.12 --max-hours 6 --cap-dollars 2 --disk 30 --push-dir "$P" --job scripts/jobs/deploy.sh --out results/s5-d8;;
  new2b-dta) P=push/s5-new3; rm -rf "$P"; mkdir -p "$P/images"; ln -s "$PWD/s5sets/images/dta" "$P/images/dta"; jq -c 'select(.id|startswith("dta19"))' push/s5-new/new.jsonl >"$P/new.jsonl"
    cp scripts/jobs/lora_infer.py results/s2-1/adapter-r8-s1000.safetensors "$P/"; sed 's/^python .*new-baseline.*$//' scripts/jobs/lora-new.sh >/tmp/lora-rest3.sh
    scripts/rent.sh --study s5new3 --image "$TRAIN" --gpu "RTX 3060" --min-gpu-ram-mb 11000 --max-dph 0.12 --max-hours 2 --cap-dollars 1 --disk 30 --push-dir "$P" --job /tmp/lora-rest3.sh --out results/s5-new3;;
  sweep) : "${GPU_CT:?set GPU_CT to the id of the GPU client container}"; P=push/s7; rm -rf "$P"; mkdir -p "$P/c" "$P/rt"; S=s7; D=${GPU_STUDY_DEV:-/tank/usnm-dev/gpu-studies}/data/conv/austrian
    python3 -c "
import json
s=json.load(open('s7/selection.json')); m=json.load(open('s7/crops/manifest.json'))
for u,c in zip(s,m): print(u['job'][:16]+'.'+u['crop']+'\\t'+c['file']+'\\t'+str(u['max_tokens'])+'\\t'+u['lang']+'\\t'+u['stratum'])
" >s7/n529.tsv
    cut -f1,2,3 s7/n529.tsv | awk -F'\t' '{print $1"\tc/"substr($2,7)"\t"$3}' >"$P/list.tsv"; ln -s "$PWD"/s7/crops/*.png "$P/c/"
    jq -r '[.id,.image]|@tsv' refs/ml-52.jsonl | while IFS=$'\t' read -r i r; do ln -s "$PWD/bench-v1.1.0/usnm-ocr-bench-v1.1.0/$r" "$P/c/"; printf '%s\tc/%s\t2048\n' "$i" "${r#images/}"; done >>"$P/list.tsv"
    jq -r .crop_id "$D/crops.jsonl" | while read -r c; do printf '%s %s\n' "$(printf 'gpu-studies-202611:s7:%s' "$c" | sha256sum | cut -d' ' -f1)" "$c"; done | LC_ALL=C sort | head -60 | cut -d' ' -f2 >s7/austrian.ids
    jq -c --rawfile l s7/austrian.ids '($l|split("\n")) as $x|select(.crop_id as $i|$x|index($i))|{id:.crop_id,ref:.transcription,page:.title,source:"austrian",lang:"deu",file:(.image|sub("images/";""))}' "$D/crops.jsonl" >s7/austrian.jsonl
    jq -r '.file' s7/austrian.jsonl | while read -r f; do ln -s "$D/images/$f" "$P/c/"; done; jq -r '[.id,("c/"+.file),"2048"]|@tsv' s7/austrian.jsonl >>"$P/list.tsv"
    wc -l "$P/list.tsv"; pct exec "$GPU_CT" -- tar -C /var/lib/boinc-client/projects/boinc.usnewsmap.com -chf - --transform 's/^usnm_qwen_1.15_x86_64-pc-linux-gnu_nvidia_vulkan_8b_//' $(pct exec "$GPU_CT" -- ls /var/lib/boinc-client/projects/boinc.usnewsmap.com | grep '^usnm_qwen_1.15_x86_64-pc-linux-gnu_nvidia_vulkan_8b_') | tar -C "$P/rt" -xf -
    pct exec "$GPU_CT" -- sh -c 'ls -l /var/lib/boinc-client/projects/boinc.usnewsmap.com/usnm_qwen_1.15_x86_64-pc-linux-gnu_nvidia_vulkan_8b' >"s7/native-app.txt"; cp "$P/rt"/usnm_qwen_1.15_x86_64-pc-linux-gnu_nvidia_vulkan_8b "$P/rt/llama-server" 2>/dev/null; chmod +x "$P/rt/"* 2>/dev/null
    scripts/rent.sh --study s7 --image ghcr.io/tgoodyear/usnm-boinc-worker@sha256:6676d88226f050c63ad821c220aacd1205ac9f35c964c02dbdca8b93b031193e --gpu "RTX 3060" --min-gpu-ram-mb 11000 --max-dph 0.12 --max-hours 6 --cap-dollars 2 --disk 30 --push-dir "$P" --job scripts/jobs/s7.sh --out results/s7;;
  test8b) P=push/s5-t83; rm -rf "$P"; cp -r push/s5-t82 "$P"; echo adapter >"$P/part.txt"; cp scripts/jobs/lora8b-2.sh /tmp/lora8b-2b.sh
    scripts/rent.sh --study s5t83 --image "$TRAIN" --gpu "RTX 4090" --max-dph 0.55 --max-hours 6 --cap-dollars 4 --disk 70 --push-dir "$P" --job scripts/jobs/lora8b-2.sh --out results/s5-t83;;
  test8c) P=push/s5-t84; rm -rf "$P"; cp -r push/s5-t82 "$P"; echo baseline >"$P/part.txt"; tail -n +1001 push/s5-t82/all.jsonl >"$P/all.jsonl"
    scripts/rent.sh --study s5t84 --image "$TRAIN" --gpu "RTX 4090" --max-dph 0.55 --max-hours 3 --cap-dollars 3 --disk 70 --push-dir "$P" --job scripts/jobs/lora8b-2.sh --out results/s5-t84;;
  test8tail) P=push/s5-t8t-$PART; rm -rf "$P"; cp -r push/s5-t82 "$P"; echo "$PART" >"$P/part.txt"; tail -n +$START push/s5-t82/all.jsonl >"$P/all.jsonl"
    scripts/rent.sh --study s5t8$PART --image "$TRAIN" --gpu "RTX 4090" --max-dph 0.55 --max-hours 3 --cap-dollars 3 --disk 70 --push-dir "$P" --job scripts/jobs/lora8b-2.sh --out results/s5-t8t-$PART;;
  deploy8s) P=push/s5-d8s; rm -rf "$P"; mkdir -p "$P"; cp -rL push/s5-d8/images "$P/"; cp scripts/jobs/qwen.sh "$P/"; cut -f1 results/s5-d8/stock8b.b64 | LC_ALL=C sort -u >/tmp/d8done
    awk -F'\t' 'NR==FNR{d[$1]=1;next} !($1 in d)' /tmp/d8done push/s5-d8/list.tsv >"$P/list.tsv"; wc -l "$P/list.tsv"
    printf 'stock8b\tQwen3VL-8B-Instruct-Q4_K_M.gguf\tmmproj-Qwen3VL-8B-Instruct-Q8_0.gguf\n' >"$P/models.tsv"
    scripts/rent.sh --study s5d8s --image ghcr.io/tgoodyear/usnm-boinc-worker@sha256:6676d88226f050c63ad821c220aacd1205ac9f35c964c02dbdca8b93b031193e --gpu "RTX 3060" --min-gpu-ram-mb 11000 --max-dph 0.12 --max-hours 3 --cap-dollars 5 --disk 30 --push-dir "$P" --job scripts/jobs/deploy.sh --out results/s5-d8s;;
  deploy8l) P=push/s5-d8l; rm -rf "$P"; mkdir -p "$P"; cp -rs "$PWD/push/s5-d8/images" "$P/"; cp scripts/jobs/qwen.sh push/s5-d8/list.tsv "$P/"; ln -s "$PWD/results/s5-x8/qwen8b-lora-Q4_K_M.gguf" "$P/"
    printf 'lora8b\t/work/in/qwen8b-lora-Q4_K_M.gguf\tmmproj-Qwen3VL-8B-Instruct-Q8_0.gguf\n' >"$P/models.tsv"
    scripts/rent.sh --study s5d8l --image ghcr.io/tgoodyear/usnm-boinc-worker@sha256:6676d88226f050c63ad821c220aacd1205ac9f35c964c02dbdca8b93b031193e --gpu "RTX 4090" --max-dph 0.55 --max-hours 3 --cap-dollars 5 --disk 30 --push-dir "$P" --job scripts/jobs/deploy.sh --out results/s5-d8l;;
  train8) P=push/s5-t8; rm -rf "$P"; mkdir -p "$P"; ln -s "$PWD/lora/images" "$P/images"
    cp lora/train.jsonl lora/validation.jsonl scripts/jobs/lora_train.py scripts/jobs/lora_infer.py analysis/s5/guard.txt "$P/"
    scripts/rent.sh --study s5t8 --image "$TRAIN" --gpu "${TRAIN_GPU:-RTX 3090}" --max-dph "${TRAIN_DPH:-0.30}" --max-hours 14 --cap-dollars 6 --disk 70 --push-dir "$P" --job scripts/jobs/lora8b-1.sh --out results/s5-t8;;
  *) exit 2;; esac
