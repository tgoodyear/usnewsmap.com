"""On-prem adapter for the durable, two-review BOINC bootstrap lifecycle."""
import hashlib
import json
from pathlib import Path
import re
import shlex
import subprocess
import sys

from bootstrap_pipeline import Blocked, CommandFailed, Pipeline, PipelineError, atomic, fingerprint, load, release_mode_args
from onprem_artifacts import BUILD_TIMED_OUT, BUILD_WAIT_MARGIN_SECS, BUSY, COHORT_PINS, validate

# A helper from before the shared build limit (#2493) gives each of its four image builds 4 hours.
LEGACY_BUILD_SECS = 4 * 14400
# ssh's own exit status when the connection fails or is lost.
SSH_FAILED = 255


def build_limit_secs(helper):
    """The longest the build operation of this onprem_artifacts.py text may hold the step lock.

    The build runs the helper archived at the pinned commit, not the one beside this pipeline, so
    a phase pinned before the shared limit still builds under the old per-image limits."""
    found = re.search(r"^BUILD_STAGE_SECS = ([1-9][0-9]{0,5})$", helper, re.MULTILINE)
    return int(found.group(1)) if found else LEGACY_BUILD_SECS



def load_onprem(path, args):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", args.onprem_host or ""):
        raise PipelineError("on-prem execution requires a valid --onprem-host")
    if not re.fullmatch(r"[1-9][0-9]{2,8}", args.onprem_ct or ""):
        raise PipelineError("on-prem execution requires a valid --onprem-ct")
    original = json.loads(path.read_text())
    kind = original.get("kind", "container")
    if kind == "container":
        config, _ = load(path, {key: value for key, value in original.items() if key != "kind"})
        config["kind"] = kind
    elif kind == "native":
        required = {"env", "app", "version", "platform", "plan_class", "signing_host",
                    "acceptance_config", "kind", "binary", "binary_sha256", "binary_source"}
        if set(original) not in (required, required | {"extra_files"}) or not all(
                isinstance(original[k], str) for k in required):
            raise PipelineError("native configuration requires the documented binary provenance fields")
        # Reuse the common field validation without weakening Azure's container-only contract.
        common = {key: value for key, value in original.items()
                  if key not in {"kind", "binary", "binary_sha256", "binary_source", "extra_files"}}
        if (common["platform"] != "x86_64-pc-linux-gnu" or
                (common["app"], common["plan_class"]) not in
                (("usnm_quality", ""), ("usnm_qwen", "mt"), ("usnm_qwen", "nvidia_cuda_8b"),
                 ("usnm_qwen", "nvidia_cuda_2b"), ("usnm_qwen", "intel_vulkan_8b"),
                 ("usnm_qwen", "nvidia_vulkan_8b"), ("usnm_qwen", "nvidia_vulkan_6gb_8b"),
                 ("usnm_qwen", "nvidia_vulkan_2b"), ("usnm_qwen", "amd_vulkan_8b"))):
            raise PipelineError("unsupported native on-prem release contract")
        if (common["env"] not in ("dev", "prod")
                or not re.fullmatch(r"[1-9][0-9]*\.[0-9]{1,2}", common["version"])
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", common["signing_host"])):
            raise PipelineError("invalid native release configuration")
        config = dict(original)
        for key in ("acceptance_config", "binary"):
            config[key] = str((path.resolve().parent / config[key]).resolve())
        config["extra_files"] = original.get("extra_files", {})
        if not isinstance(config["extra_files"], dict):
            raise PipelineError("native extra_files must be a mapping")
        for logical, entry in config["extra_files"].items():
            if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", logical)
                    or not isinstance(entry, dict) or set(entry) != {"path", "sha256", "source_commit"}
                    or not all(isinstance(v, str) for v in entry.values())):
                raise PipelineError("invalid native extra-file provenance")
            entry["path"] = str((path.resolve().parent / entry["path"]).resolve())
        verify_binary(config)
    else:
        raise PipelineError("unsupported on-prem release kind")
    acceptance = Path(config["acceptance_config"])
    value = json.loads(acceptance.read_text())
    if value.get("client", {}).get("mode") != "existing":
        raise PipelineError("on-prem acceptance requires independent existing clients")
    config.update(onprem_host=args.onprem_host, onprem_ct=args.onprem_ct)
    return config, fingerprint({"config": config, "acceptance_sha256":
                               hashlib.sha256(acceptance.read_bytes()).hexdigest()})


def verify_binary(config):
    if (not re.fullmatch(r"[0-9a-f]{64}", config["binary_sha256"])
            or not re.fullmatch(r"[0-9a-f]{40}", config["binary_source"])
            or hashlib.sha256(Path(config["binary"]).read_bytes()).hexdigest() != config["binary_sha256"]):
        raise PipelineError("native binary provenance/checksum mismatch")
    for entry in config.get("extra_files", {}).values():
        if (not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
                or not re.fullmatch(r"[0-9a-f]{40}", entry["source_commit"])
                or hashlib.sha256(Path(entry["path"]).read_bytes()).hexdigest() != entry["sha256"]):
            raise PipelineError("native extra-file provenance/checksum mismatch")
    if config["app"] == "usnm_qwen":
        required = {"llama-server", "llama.lock", "weights.lock"}
        if config["plan_class"] == "amd_vulkan_8b":
            required.add("usnm-amd-device-map")
        if config["plan_class"] in ("amd_vulkan_8b", "nvidia_vulkan_6gb_8b", "nvidia_vulkan_2b"):
            required |= {"libggml.so", "libggml-base.so", "libggml-vulkan.so"}
        if not required.issubset(config.get("extra_files", {})):
            raise PipelineError("native Qwen is missing required reviewed extra-file inputs")


class OnpremPipeline(Pipeline):
    topology = "onprem"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.environment_settings = self.settings
        self.settings = f"boinc/infra/boinc/releases/{self.config['env']}-onprem-{self.config['app']}-{self.config['plan_class'] or 'default'}.json"
        self.worker_pin = None
        self.remote_directory = "/root/.usnm-bootstrap-" + self.state["id"]

    def ssh(self, command, **limits):
        return self.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
                         "root@" + self.config["onprem_host"], command], **limits)

    def ct(self, command, **limits):
        return self.ssh("pct exec " + self.config["onprem_ct"] +
                        " -- env -u XDG_RUNTIME_DIR PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin bash -c " +
                        shlex.quote(command), **limits)

    def remote(self, work, action, value, **limits):
        program = self.remote_directory + "/source/boinc/scripts/onprem_artifacts.py"
        try:
            return json.loads(self.ct("python3 " + shlex.quote(program) + " --operation " +
                                      shlex.quote(action) + " --payload " + shlex.quote(json.dumps(value)),
                                      **limits))
        except CommandFailed as exc:
            if exc.returncode != BUSY:
                raise
            # Nothing ran, so this is a wait, not an ambiguous failure: rerunning resumes the phase.
            raise Blocked("another step holds the production step lock; " + action +
                          " did not start, rerun to resume") from exc

    def preflight(self):
        manifest_path = self.settings
        self.settings = self.environment_settings
        try:
            super().preflight()
        finally:
            self.settings = manifest_path
        if not self.args.dry_run and not self.args.authorize_runtime_install:
            raise PipelineError("on-prem execution requires --authorize-runtime-install; this permits a reviewed server restart")
        files = self.git("ls-tree", "-r", "--name-only", self.main()).splitlines()
        for name in ("boinc/scripts/onprem_pipeline.py", "boinc/scripts/onprem_artifacts.py",
                     "boinc/scripts/onprem_acceptance.py"):
            if name not in files:
                raise PipelineError("missing reviewed main on-prem entrypoint: " + name)
        if self.config["kind"] == "native":
            verify_binary(self.config)

    def execute(self):
        result = super().execute()
        if "cohort_pin" in self.state:
            result["cohort_pin"] = self.state["cohort_pin"]
        if result.get("complete"):
            result["staging"] = self.remove_staging()
        return result

    def remove_staging(self):
        """Removes this run's staging directory in the container once every phase is done.

        It holds the archived source and the per-image ID receipts of the build. The verifications
        and the acceptance phase run scripts from it, so it stays until the run is complete. The
        images are in the container's image store and the manifest is on main, so nothing later
        reads it. A removal that fails leaves the run complete: it is recorded as "left", and the
        next invocation of the completed run tries again.
        """
        if self.state.get("staging") == "removed":
            return "removed"
        outcome = "left"
        # The id is this pipeline's own uuid4().hex. Anything else in the state is not removed.
        if re.fullmatch(r"/root/\.usnm-bootstrap-[0-9a-f]{32}", self.remote_directory):
            try:
                self.ct("rm -rf -- " + shlex.quote(self.remote_directory), timeout=300)
                outcome = "removed"
            except (CommandFailed, subprocess.TimeoutExpired):
                pass
        if outcome == "left":
            print("staging directory in the container was not removed; rerun the completed pipeline "
                  "to try again", file=sys.stderr)
        self.state["staging"] = outcome
        self.save()
        return outcome

    def release(self):
        return {key: self.config[key] for key in ("app", "version", "platform", "plan_class", "kind")}

    def check_images(self, images, keys):
        for key in keys:
            pattern = (r"ghcr\.io/tgoodyear/usnm-boinc-worker@sha256:[0-9a-f]{64}"
                       if key == "worker" else r"sha256:[0-9a-f]{64}")
            if not re.fullmatch(pattern, images.get(key) or ""):
                raise PipelineError("missing immutable on-prem " + key + " artifact")

    def image_keys(self, appver=False):
        return ("base", "bin", "server", "bridge") + (
            ("worker",) if self.config["kind"] == "container" else ()) + (("appver",) if appver else ())

    def candidate(self, work):
        value = self.read_settings(work)
        try:
            validate(value)
        except (ValueError, KeyError, TypeError) as exc:
            raise PipelineError("invalid on-prem artifact manifest") from exc
        if (value["env"] != self.config["env"] or value["host"] != self.config["onprem_host"]
                or value["ct"] != self.config["onprem_ct"] or value["release"] != self.release()):
            raise PipelineError("on-prem manifest target/release mismatch")
        return value

    def review(self, label, work, keys):
        value = self.candidate(work)
        self.check_images(value["images"], keys)
        if label == "runtime":
            if "appver" in value["images"] or "signing_source" in value:
                raise PipelineError("runtime candidate must precede signing")
            if value["source_commit"] != self.state["workspaces"]["artifacts"]["commit"]:
                raise PipelineError("runtime source differs from isolated reviewed source")
        else:
            expected = json.loads(json.dumps(self.state["reviews"]["runtime"]["settings"]))
            expected["images"]["appver"] = value["images"]["appver"]
            expected["signing_source"] = self.state["workspaces"]["signing"]["commit"]
            if value != expected:
                raise PipelineError("signing changed reviewed runtime/worker provenance")
        self.review_candidate(label, work, value, None, {self.settings})

    def assert_reviewed(self, work, label):
        super().assert_reviewed(work, label)
        self.candidate(work)
        # The unrelated Azure settings are not an on-prem image fallback, but the
        # signing key/topology must still be the current reviewed environment.
        current = self.git("show", self.main() + ":" + self.environment_settings)
        if json.loads((work / self.environment_settings).read_text()) != json.loads(current):
            raise PipelineError("reviewed environment changed; refusing stale signing or installation")

    def build(self, work):
        commit = self.state["workspaces"]["artifacts"]["commit"]
        archive = self.directory / "source.tar"
        self.git("archive", "--format=tar", "--output", str(archive), commit)
        checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
        upload = self.remote_directory + ".tar"
        self.run(["scp", "-q", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
                  str(archive), "root@" + self.config["onprem_host"] + ":" + upload])
        self.ct("mkdir -p -m 700 " + self.remote_directory)
        self.ssh("pct push " + self.config["onprem_ct"] + " " + upload + " " + upload +
                 " && rm -- " + upload)
        source = self.remote_directory + "/source"
        self.ct("echo " + shlex.quote(checksum + "  " + upload) +
                " | sha256sum -c - >/dev/null && mkdir -p -m 700 " + source +
                " && tar -xf " + upload + " -C " + source + " && rm -- " + upload)
        # The wait outlasts the pinned helper's own limit (#2493), so the build ends and frees the
        # step lock before this stops waiting for it.
        limit = build_limit_secs(self.git("show", commit + ":boinc/scripts/onprem_artifacts.py"))
        wait = limit + BUILD_WAIT_MARGIN_SECS
        still_held = ("; its supervisor may still be running in the container and holding the production "
                      "step lock, so check that it has ended before --approve-retry server")
        try:
            images = self.remote(work, "build", {"source": source, "commit": commit}, timeout=wait)
        except subprocess.TimeoutExpired as exc:
            raise PipelineError(f"the image build did not report within {wait} s" + still_held) from exc
        except CommandFailed as exc:
            if exc.returncode == BUILD_TIMED_OUT:
                raise PipelineError(
                    f"the image builds passed their shared limit of {limit} s and were ended with their "
                    "process group; a process that left the group could still hold the production step "
                    "lock, so check that none is left before --approve-retry server, which resumes from "
                    "the images already built") from exc
            if exc.returncode == SSH_FAILED:
                raise PipelineError("the connection failed or was lost during the image build" + still_held) from exc
            raise
        images["worker"] = None
        value = dict(schema=1, env=self.config["env"], host=self.config["onprem_host"],
                     ct=self.config["onprem_ct"], source_commit=commit,
                     release=self.release(), images=images, worker=None)
        path = work / self.settings
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic(path, value)

    def worker(self, work):
        if self.config["kind"] == "native":
            verify_binary(self.config)
        else:
            super().worker(work)
        value = self.read_settings(work)
        value["worker"] = ({"sha256": self.config["binary_sha256"], "source_commit": self.config["binary_source"],
                            "extra_files": {logical: {key: entry[key] for key in ("sha256", "source_commit")}
                                            for logical, entry in self.config.get("extra_files", {}).items()}}
                           if self.config["kind"] == "native" else
                           {"source_commit": self.state["worker_commit"], "run": self.state["worker_build"],
                            "attempt": self.state["worker_attempt"], "receipt_sha256": self.state["worker_receipt_sha256"]})
        atomic(work / self.settings, value)

    def acceptance(self, work, dry_run=False):
        original = self.config["acceptance_config"]
        value = json.loads(Path(original).read_text())
        image = ("sha256:" + "0" * 64) if dry_run else self.candidate(work)["images"]["bridge"]
        command = ("pct exec " + self.config["onprem_ct"] +
                   " -- env -u XDG_RUNTIME_DIR PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin python3 " +
                   self.remote_directory + "/source/boinc/scripts/onprem_acceptance.py --expected-image " + image)
        value["server_command"] = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
                                   "root@" + self.config["onprem_host"], command]
        # Existing-client adapter paths are left exactly as reviewed by the operator.
        generated = self.directory / "onprem-acceptance-config.json"
        atomic(generated, value)
        self.config["acceptance_config"] = str(generated)
        try:
            super().acceptance(work, dry_run)
        finally:
            self.config["acceptance_config"] = original

    def phase(self, phase):
        if phase == "base":
            self.ct("test -r /etc/usnm-boinc/server.env && test -r /etc/usnm-boinc/bridge.env"
                    " && command -v podman >/dev/null && command -v usnm-boinc-step >/dev/null"
                    " && systemctl is-active --quiet usnm-boinc-mysql.service"
                    " && systemctl is-active --quiet usnm-boinc-server.service")
        elif phase in ("server", "worker", "review-runtime"):
            work = self.workspace("artifacts")
            if phase == "server":
                if self.git("status", "--porcelain", "--untracked-files=normal", cwd=work):
                    raise PipelineError("clean reviewed source required before local build")
                self.build(work)
            elif phase == "worker":
                self.worker(work)
            else:
                self.review("runtime", work, self.image_keys())
        elif phase == "runtime":
            work = self.workspace("runtime")
            self.assert_reviewed(work, "runtime")
            pin = self.remote(work, "install", self.candidate(work)).get("cohort_pin")
            # Fixed words only: nothing the host printed reaches the state or the terminal.
            self.state["cohort_pin"] = pin if pin in COHORT_PINS else "unknown"
            if self.state["cohort_pin"] == "updated-renew-pin-left":
                print("cohort controller pin moved, but the window renewer's pin was not; renewal stops "
                      "until its settings are pinned by hand", file=sys.stderr)
            elif self.state["cohort_pin"] == "updated-controller-unseen":
                print("cohort controller pin moved, but its unit was not seen idle before the step lock "
                      "was released; a start that read the old pin can still stop the window", file=sys.stderr)
            elif self.state["cohort_pin"] not in ("absent", "unchanged", "updated"):
                print("cohort controller pin not moved (" + self.state["cohort_pin"] + "); its window stops "
                      "until config.xml is reviewed and pinned by hand", file=sys.stderr)
        elif phase in ("sign", "review-app"):
            work = self.workspace("signing")
            if phase == "review-app":
                self.review("app", work, self.image_keys(appver=True))
                return
            self.assert_reviewed(work, "runtime")
            self.remote(work, "verify", self.candidate(work))
            receipt = self.directory / "signed-artifact.json"
            args = ["--prepare-only", "--signing-host", self.config["signing_host"],
                    "--onprem-host", self.config["onprem_host"], "--onprem-ct", self.config["onprem_ct"],
                    "--onprem-manifest", self.settings, "--artifact-receipt", str(receipt),
                    "--kind", self.config["kind"]]
            for key in ("app", "version", "platform", "plan_class"):
                args += ["--" + key.replace("_", "-"), self.config[key]]
            if self.config["kind"] == "native":
                verify_binary(self.config)
                args += ["--binary", self.config["binary"], "--binary-sha256", self.config["binary_sha256"]]
                for logical, entry in self.config.get("extra_files", {}).items():
                    args += ["--extra-file", logical + "=" + entry["path"]]
            else:
                args += ["--worker-image", self.worker_for_signing(work)]
            args += release_mode_args(self.config)
            self.script(work, "boinc-app-release.sh", *args)
            signed = json.loads(receipt.read_text())
            value = self.candidate(work)
            expected = {"schema": 1, "image": signed.get("image"),
                        "source_commit": self.state["workspaces"]["signing"]["commit"],
                        "server_image": value["images"]["bridge"]}
            if signed != expected:
                raise PipelineError("signed artifact receipt differs from reviewed source/runtime")
            self.check_images({"appver": signed["image"]}, ("appver",))
            value["images"]["appver"] = signed["image"]
            value["signing_source"] = signed["source_commit"]
            atomic(work / self.settings, value)
        elif phase in ("publish", "acceptance"):
            work = self.workspace("release")
            self.assert_reviewed(work, "app")
            value = self.candidate(work)
            self.remote(work, "verify", value)
            if phase == "publish":
                # The verify above just released the lock, and queued steps take it first.
                self.ct("USNM_BOINC_STEP_LOCK_WAIT_SECS=300 usnm-boinc-step --env " + self.config["env"] +
                        " --target publish --step publish --image " + value["images"]["appver"] + " --wait-mins 30")
            else:
                self.acceptance(work)
