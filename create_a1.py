"""Get an OCI Always Free Ampere A1 instance, ideally 2 OCPU / 12 GB.

Runs from GitHub Actions. GitHub runs scheduled workflows far less often than
the cron asks (often only a few times a day), so one run keeps retrying inside
the job for up to LOOP_MINUTES, waiting RETRY_SECONDS between attempts.

Each attempt:
  * No A1 yet   -> launch the sizes in SHAPES in order (workflow uses only
                   1 OCPU/6 GB: two launches back to back hit "Too many requests").
                   Got 2/12 -> issue "done" and stop.
                   Got 1/6  -> issue "got 1 OCPU, still trying for 2" and go on.
  * A1 with < 2 OCPU -> ask OCI whether 2/12 capacity is free (capacity report,
                   no reboot). Only if it is, resize the SAME instance to 2/12
                   (this reboots it). Success -> issue "done" and stop.
  * A1 with 2 OCPU -> issue "done" and stop.
Never launches a second instance and never asks for more than 2 OCPU / 12 GB.
"Out of capacity" is retried; "Too many requests" waits BACKOFF_SECONDS.

The repository is public, so its logs are public: this script never prints the
public IP or OCIDs. Writes stop=true to GITHUB_OUTPUT when the workflow should
turn itself off (finished, or a settings/permission error).
"""
import contextlib
import datetime
import io
import json
import os
import sys
import time
import urllib.request

import oci

REQUIRED = [
    "OCI_USER_OCID",
    "OCI_TENANCY_OCID",
    "OCI_FINGERPRINT",
    "OCI_PRIVATE_KEY",
    "OCI_SUBNET_OCID",
    "SSH_PUBLIC_KEY",
]

REGION = os.environ.get("OCI_REGION", "ap-osaka-1")
NAME = os.environ.get("INSTANCE_NAME", "works")
SHAPE = "VM.Standard.A1.Flex"
# "ocpus/memory_gb" pairs launched in order on each attempt.
SHAPES = [
    tuple(float(x) for x in s.split("/"))
    for s in os.environ.get("SHAPES", "2/12,1/6").split(",")
    if s.strip()
]
# Size we finally want; a smaller instance is resized up to it.
TARGET_OCPUS, TARGET_MEM = (float(x) for x in os.environ.get("TARGET", "2/12").split("/"))
LOOP_MINUTES = float(os.environ.get("LOOP_MINUTES", "0"))
RETRY_SECONDS = float(os.environ.get("RETRY_SECONDS", "90"))
BACKOFF_SECONDS = float(os.environ.get("BACKOFF_SECONDS", "300"))
# Running total of attempts across runs (the workflow keeps this file in the
# Actions cache between runs).
COUNT_FILE = os.environ.get("COUNT_FILE", "")
LIVE_STATES = {"PROVISIONING", "STARTING", "RUNNING", "STOPPING", "STOPPED"}


class Fatal(Exception):
    pass


class Slow(Exception):
    """Too many requests."""


def output(key, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")
    print(f"[output] {key}={value}")


def notify(title, body):
    """Open an issue (GitHub e-mails the owner). Best effort."""
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GH_TOKEN")
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "")
    print(f"[notify] {title}")
    if not (repo and token):
        return
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/issues",
        data=json.dumps({"title": title, "body": f"@{owner} {body}"}).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        },
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=30).read()
    except Exception as e:
        print(f"(issue not created: {type(e).__name__})")


def finish(ocpus, mem):
    notify(
        "A1 서버 준비 완료",
        f"오라클 A1 서버 '{NAME}'가 {ocpus:g} OCPU / {mem:g} GB로 준비됐어요. "
        "공인 IP는 OCI 콘솔 > 컴퓨트 > 인스턴스에서 확인하세요(공개 저장소라 여기엔 적지 않아요). "
        "자동 재시도는 꺼졌어요. 이제 OCI에서 이 API 키를 삭제하고 이 저장소의 Secrets도 지워 주세요.",
    )
    output("stop", "true")


def fatal(reason):
    print(f"FATAL: {reason}")
    notify(
        "A1 자동 재시도 멈춤: 설정 오류",
        f"설정 문제로 재시도를 멈췄어요: {reason}. Secrets 또는 OCI 권한을 고친 뒤 "
        "Actions 탭에서 이 워크플로를 다시 켜고(Enable) Run workflow를 누르세요.",
    )
    output("stop", "true")
    return 0


KST = datetime.timezone(datetime.timedelta(hours=9))


def kst_now():
    return datetime.datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S KST")


def load_counts():
    """(runs, attempts) so far. File holds "runs attempts" (older: "attempts")."""
    try:
        with open(COUNT_FILE, encoding="utf-8") as f:
            parts = f.read().split()
    except OSError:
        return 0, 0
    try:
        nums = [int(x) for x in parts]
    except ValueError:
        return 0, 0
    if len(nums) >= 2:
        return nums[0], nums[1]
    return 0, (nums[0] if nums else 0)


def save_counts(act, total, n):
    if COUNT_FILE:
        with open(COUNT_FILE, "w", encoding="utf-8") as f:
            f.write(f"{act} {total}")
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"Act {act}: 이번 실행 {n}번 시도, 누적 {total}번\n")


def main():
    missing = [k for k in REQUIRED if not os.environ.get(k, "").strip()]
    if missing:
        print("Secrets not set yet, skipping: " + ", ".join(missing))
        return 0

    for ocpus, mem in SHAPES + [(TARGET_OCPUS, TARGET_MEM)]:
        if ocpus > 2 or mem > 12:
            return fatal(f"SHAPES 값 {ocpus:g}/{mem:g} 이 Always Free 한도(2/12)를 넘어요.")

    tenancy = os.environ["OCI_TENANCY_OCID"].strip()
    compartment = os.environ.get("OCI_COMPARTMENT_OCID", "").strip() or tenancy
    config = {
        "user": os.environ["OCI_USER_OCID"].strip(),
        "tenancy": tenancy,
        "fingerprint": os.environ["OCI_FINGERPRINT"].strip(),
        "key_content": os.environ["OCI_PRIVATE_KEY"].replace("\\n", "\n").strip() + "\n",
        "region": REGION,
    }
    try:
        oci.config.validate_config(config)
    except Exception as e:  # bad OCID/fingerprint/key format
        return fatal(f"Secrets 형식 오류: {type(e).__name__}")
    bot = Bot(config, compartment, tenancy)

    deadline = time.time() + LOOP_MINUTES * 60
    act, total = load_counts()
    act += 1
    n = 0
    while True:
        n += 1
        total += 1
        save_counts(act, total, n)
        head = f"Act {act} | {n}번째 (누적 {total}) | {kst_now()}"
        wait = RETRY_SECONDS
        stop = None
        buf = io.StringIO()
        # Everything this attempt prints goes on ONE log line.
        with contextlib.redirect_stdout(buf):
            try:
                if bot.attempt():
                    stop = "done"
            except Fatal as e:
                stop = ("fatal", str(e))
            except Slow:
                print(f"Too many requests, waiting {BACKOFF_SECONDS:g} s")
                wait = BACKOFF_SECONDS
            except oci.exceptions.ServiceError as e:
                if e.status in (400, 401, 404) or e.code in ("NotAuthenticated", "NotAuthorizedOrNotFound"):
                    stop = ("fatal", f"권한/인증 오류 {e.status} {e.code}")
                else:
                    print(f"Temporary error {e.status} {e.code}")
            except Exception as e:  # network hiccup etc.
                print(f"Temporary error {type(e).__name__}")
        parts = [x.strip() for x in buf.getvalue().splitlines() if x.strip()]
        print(" | ".join([head] + parts), flush=True)
        if stop == "done":
            return 0
        if stop:
            return fatal(stop[1])
        if time.time() + wait > deadline:
            print("Run time used up. The next scheduled run continues.")
            return 0
        time.sleep(wait)


def is_slow(e):
    return e.status == 429 or "too many requests" in (e.message or "").lower()


class Bot:
    def __init__(self, config, compartment, tenancy):
        self.compute = oci.core.ComputeClient(config)
        self.identity = oci.identity.IdentityClient(config)
        self.compartment = compartment
        self.tenancy = tenancy
        self.ad = None
        self.image = None

    def attempt(self):
        """One try. True = finished (workflow should stop)."""
        existing = [
            i
            for i in oci.pagination.list_call_get_all_results(
                self.compute.list_instances, compartment_id=self.compartment
            ).data
            if i.lifecycle_state in LIVE_STATES and i.shape == SHAPE
        ]
        if existing:
            existing.sort(key=lambda i: (i.display_name != NAME, -(i.shape_config.ocpus or 0)))
            return self.grow(existing[0])
        return self.launch()

    # --- no A1 yet: launch one --------------------------------------------
    def launch(self):
        if self.ad is None:
            self.ad = self.identity.list_availability_domains(compartment_id=self.tenancy).data[0].name
            images = self.compute.list_images(
                compartment_id=self.compartment,
                operating_system="Canonical Ubuntu",
                operating_system_version="24.04",
                shape=SHAPE,
                sort_by="TIMECREATED",
                sort_order="DESC",
            ).data
            images = [im for im in images if "Minimal" not in (im.display_name or "")]
            if not images:
                raise Fatal("A1용 Ubuntu 24.04 이미지를 찾지 못했어요.")
            self.image = images[0]

        for ocpus, mem in SHAPES:
            details = oci.core.models.LaunchInstanceDetails(
                compartment_id=self.compartment,
                availability_domain=self.ad,
                display_name=NAME,
                shape=SHAPE,
                shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                    ocpus=ocpus, memory_in_gbs=mem
                ),
                source_details=oci.core.models.InstanceSourceViaImageDetails(
                    image_id=self.image.id
                ),
                create_vnic_details=oci.core.models.CreateVnicDetails(
                    subnet_id=os.environ["OCI_SUBNET_OCID"].strip(),
                    assign_public_ip=True,
                ),
                metadata={"ssh_authorized_keys": os.environ["SSH_PUBLIC_KEY"].strip()},
            )
            try:
                self.compute.launch_instance(details)
            except oci.exceptions.ServiceError as e:
                msg = (e.message or "").lower()
                if is_slow(e):
                    raise Slow()
                if "capacity" in msg:
                    print(f"Launch {ocpus:g} OCPU/{mem:g}GB: out of capacity")
                    continue
                if "limit" in msg or "quota" in msg:
                    print(f"Launch {ocpus:g} OCPU/{mem:g}GB: service limit ({e.code})")
                    continue
                raise
            print(f"**Created {ocpus:g} OCPU/{mem:g}GB!**")
            if ocpus >= TARGET_OCPUS and mem >= TARGET_MEM:
                finish(ocpus, mem)
                return True
            notify(
                f"A1 서버 {ocpus:g} OCPU 확보",
                f"오라클 A1 서버 '{NAME}'를 {ocpus:g} OCPU / {mem:g} GB로 먼저 만들었어요. "
                f"자동으로 계속 {TARGET_OCPUS:g} OCPU / {TARGET_MEM:g} GB로 늘리기를 시도해요. "
                "늘릴 때 서버가 한 번 재부팅되니, 끝났다는 알림이 오기 전엔 중요한 작업을 올리지 마세요.",
            )
            return False
        return False

    # --- A1 exists: make it 2/12 -------------------------------------------
    def grow(self, inst):
        ocpus = inst.shape_config.ocpus or 0
        mem = inst.shape_config.memory_in_gbs or 0
        if ocpus >= TARGET_OCPUS and mem >= TARGET_MEM:
            print(f"Server already {ocpus:g} OCPU/{mem:g}GB")
            finish(ocpus, mem)
            return True
        if inst.lifecycle_state != "RUNNING":
            print(f"Server {inst.lifecycle_state}, resize when RUNNING")
            return False
        if self.ad is None:
            self.ad = inst.availability_domain
        # Ask first (no reboot) so we only resize when capacity is really free.
        try:
            report = self.compute.create_compute_capacity_report(
                oci.core.models.CreateComputeCapacityReportDetails(
                    compartment_id=self.tenancy,
                    availability_domain=inst.availability_domain,
                    shape_availabilities=[
                        oci.core.models.CreateCapacityReportShapeAvailabilityDetails(
                            instance_shape=SHAPE,
                            instance_shape_config=oci.core.models.CapacityReportInstanceShapeConfig(
                                ocpus=TARGET_OCPUS, memory_in_gbs=TARGET_MEM
                            ),
                        )
                    ],
                )
            ).data
            status = report.shape_availabilities[0].availability_status
        except oci.exceptions.ServiceError as e:
            if is_slow(e):
                raise Slow()
            raise
        print(f"Resize {TARGET_OCPUS:g} OCPU/{TARGET_MEM:g}GB: capacity {status}")
        if status != "AVAILABLE":
            return False
        try:
            self.compute.update_instance(
                inst.id,
                oci.core.models.UpdateInstanceDetails(
                    shape_config=oci.core.models.UpdateInstanceShapeConfigDetails(
                        ocpus=TARGET_OCPUS, memory_in_gbs=TARGET_MEM
                    )
                ),
            )
        except oci.exceptions.ServiceError as e:
            if is_slow(e):
                raise Slow()
            if "capacity" in (e.message or "").lower():
                print(f"Resize {TARGET_OCPUS:g} OCPU/{TARGET_MEM:g}GB: out of capacity")
                return False
            raise
        print(f"Resize {TARGET_OCPUS:g} OCPU/{TARGET_MEM:g}GB: requested (reboots)")
        end = time.time() + 15 * 60
        time.sleep(30)
        while time.time() < end:
            cur = self.compute.get_instance(inst.id).data
            if cur.lifecycle_state == "RUNNING" and (cur.shape_config.ocpus or 0) >= TARGET_OCPUS:
                print(f"**Resized to {cur.shape_config.ocpus:g} OCPU/{cur.shape_config.memory_in_gbs:g}GB!**")
                finish(cur.shape_config.ocpus, cur.shape_config.memory_in_gbs)
                return True
            if cur.lifecycle_state == "RUNNING" and time.time() > end - 12 * 60:
                print("Resize did not take, will retry")
                return False
            time.sleep(20)
        print("Resize still in progress after 15 min, check next time")
        return False


if __name__ == "__main__":
    sys.exit(main())
