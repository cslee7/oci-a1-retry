"""Try to create an OCI Always Free Ampere A1 instance.

Runs from GitHub Actions. GitHub runs scheduled workflows far less often than
the cron asks (often only a few times a day), so one run keeps retrying inside
the job for up to LOOP_MINUTES. Each attempt sends ONE launch request, taking
the sizes in SHAPES in turn (default 2 OCPU/12GB, then 1 OCPU/6GB), with
RETRY_SECONDS between attempts. "Too many requests" waits BACKOFF_SECONDS and
retries the same size. Both are normal (exit 0, no failure e-mail).

Writes to GITHUB_OUTPUT:
  created=true  an A1 instance exists -> workflow opens an issue and stops
  fatal=<text>  settings/permission error -> workflow opens an issue and stops
The repository is public, so its logs are public: this script never prints the
public IP or OCIDs.
"""
import os
import sys
import time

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
# "ocpus/memory_gb" pairs, tried in order. Always Free total is 2 OCPU / 12 GB.
SHAPES = [
    tuple(float(x) for x in s.split("/"))
    for s in os.environ.get("SHAPES", "2/12,1/6").split(",")
    if s.strip()
]
LOOP_MINUTES = float(os.environ.get("LOOP_MINUTES", "0"))
RETRY_SECONDS = float(os.environ.get("RETRY_SECONDS", "90"))
BACKOFF_SECONDS = float(os.environ.get("BACKOFF_SECONDS", "300"))
LIVE_STATES = {"PROVISIONING", "STARTING", "RUNNING", "STOPPING", "STOPPED"}


def output(key, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")
    print(f"[output] {key}={value}")


class Fatal(Exception):
    pass


def main():
    missing = [k for k in REQUIRED if not os.environ.get(k, "").strip()]
    if missing:
        print("Secrets not set yet, skipping: " + ", ".join(missing))
        return 0

    for ocpus, mem in SHAPES:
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
    clients = (
        oci.core.ComputeClient(config),
        oci.identity.IdentityClient(config),
    )

    deadline = time.time() + LOOP_MINUTES * 60
    n = 0
    k = 0  # which size in SHAPES to try next
    cache = {}
    while True:
        n += 1
        ocpus, mem = SHAPES[k % len(SHAPES)]
        print(f"--- attempt {n} ({time.strftime('%H:%M:%S')} UTC) {ocpus:g} OCPU/{mem:g} GB")
        try:
            result = attempt(compartment, tenancy, *clients, ocpus, mem, cache)
        except Fatal as e:
            return fatal(str(e))
        except oci.exceptions.ServiceError as e:
            if e.status in (400, 401, 404) or e.code in ("NotAuthenticated", "NotAuthorizedOrNotFound"):
                return fatal(f"권한/인증 오류 {e.status} {e.code}")
            print(f"Temporary error {e.status} {e.code}, will retry.")
            result = "retry"
        except Exception as e:  # network hiccup etc.
            print(f"Temporary error {type(e).__name__}, will retry.")
            result = "retry"
        if result == "done":
            return 0
        if result == "slow":
            wait = BACKOFF_SECONDS  # same size again after the pause
        else:
            wait = RETRY_SECONDS
            k += 1
        if time.time() + wait > deadline:
            print("Loop time used up. The next scheduled run continues.")
            return 0
        time.sleep(wait)


def fatal(reason):
    print(f"FATAL: {reason}")
    output("fatal", reason)
    return 0


def attempt(compartment, tenancy, compute, identity, ocpus, mem, cache):
    """One launch request. Returns "done", "retry" or "slow" (rate limited)."""
    # 1) Any A1 already there (this script's or one made by hand)? -> stop,
    #    so we never go past the Always Free A1 allowance.
    existing = [
        i
        for i in oci.pagination.list_call_get_all_results(
            compute.list_instances, compartment_id=compartment
        ).data
        if i.lifecycle_state in LIVE_STATES and i.shape == SHAPE
    ]
    if existing:
        existing.sort(key=lambda i: i.display_name != NAME)
        inst = existing[0]
        print(f"A1 instance '{inst.display_name}' already exists ({inst.lifecycle_state}). Not creating another.")
        report(inst)
        return "done"

    if "image" not in cache:
        cache["ad"], cache["image"] = find_ad_and_image(compartment, tenancy, compute, identity)
    ad, image = cache["ad"], cache["image"]

    details = oci.core.models.LaunchInstanceDetails(
        compartment_id=compartment,
        availability_domain=ad,
        display_name=NAME,
        shape=SHAPE,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=ocpus, memory_in_gbs=mem
        ),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            image_id=image.id
        ),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=os.environ["OCI_SUBNET_OCID"].strip(),
            assign_public_ip=True,
        ),
        metadata={"ssh_authorized_keys": os.environ["SSH_PUBLIC_KEY"].strip()},
    )
    try:
        inst = compute.launch_instance(details).data
    except oci.exceptions.ServiceError as e:
        msg = (e.message or "").lower()
        if e.status == 429 or "too many requests" in msg:
            print(f"Too many requests, waiting {BACKOFF_SECONDS:g} s.")
            return "slow"
        if "capacity" in msg:
            print("Out of capacity.")
            return "retry"
        if "limit" in msg or "quota" in msg:
            print(f"Service limit ({e.code}).")
            return "retry"
        raise
    print(f"CREATED {NAME}: {ocpus:g} OCPU / {mem:g} GB")
    output("shape", f"{ocpus:g} OCPU / {mem:g} GB")
    report(inst)
    return "done"


def find_ad_and_image(compartment, tenancy, compute, identity):
    # Availability domain (Osaka has exactly one).
    ad = identity.list_availability_domains(compartment_id=tenancy).data[0].name
    # Newest Canonical Ubuntu 24.04 image for A1 (aarch64).
    images = compute.list_images(
        compartment_id=compartment,
        operating_system="Canonical Ubuntu",
        operating_system_version="24.04",
        shape=SHAPE,
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data
    images = [im for im in images if "Minimal" not in (im.display_name or "")]
    if not images:
        raise Fatal("A1용 Ubuntu 24.04 이미지를 찾지 못했어요.")
    print(f"AD={ad} image={images[0].display_name}")
    return ad, images[0]


def report(inst):
    # The public IP is deliberately not printed or put in the (public) issue:
    # the user reads it in the OCI console.
    output("created", "true")
    output("state", inst.lifecycle_state)


if __name__ == "__main__":
    sys.exit(main())
