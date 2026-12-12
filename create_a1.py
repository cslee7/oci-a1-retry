"""Try to create an OCI Always Free Ampere A1 instance.

Runs from GitHub Actions on a schedule. Tries each shape size in SHAPES in
order (default 2 OCPU/12GB, then 1 OCPU/6GB). "Out of capacity" and "Too many
requests" are normal and end the run successfully (exit 0) so you do not get a
failure e-mail every 5 minutes. Writes created=true to GITHUB_OUTPUT when an
instance exists, so the workflow can stop itself and notify you.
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
LIVE_STATES = {"PROVISIONING", "STARTING", "RUNNING", "STOPPING", "STOPPED"}


def output(key, value):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")
    print(f"[output] {key}={value}")


def main():
    missing = [k for k in REQUIRED if not os.environ.get(k, "").strip()]
    if missing:
        print("Secrets not set yet, skipping: " + ", ".join(missing))
        return 0

    for ocpus, mem in SHAPES:
        if ocpus > 2 or mem > 12:
            print(f"Refusing {ocpus} OCPU/{mem} GB: above the Always Free limit (2/12).")
            return 1

    tenancy = os.environ["OCI_TENANCY_OCID"].strip()
    compartment = os.environ.get("OCI_COMPARTMENT_OCID", "").strip() or tenancy
    config = {
        "user": os.environ["OCI_USER_OCID"].strip(),
        "tenancy": tenancy,
        "fingerprint": os.environ["OCI_FINGERPRINT"].strip(),
        "key_content": os.environ["OCI_PRIVATE_KEY"].replace("\\n", "\n").strip() + "\n",
        "region": REGION,
    }
    oci.config.validate_config(config)
    compute = oci.core.ComputeClient(config)
    identity = oci.identity.IdentityClient(config)
    network = oci.core.VirtualNetworkClient(config)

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
        report(compute, network, compartment, inst)
        return 0

    # 2) Availability domain (Osaka has exactly one).
    ad = identity.list_availability_domains(compartment_id=tenancy).data[0].name

    # 3) Newest Canonical Ubuntu 24.04 image for A1 (aarch64).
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
        print("No Ubuntu 24.04 image found for A1.Flex.")
        return 1
    image = images[0]
    print(f"AD={ad} image={image.display_name}")

    for ocpus, mem in SHAPES:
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
                print(f"{ocpus:g} OCPU/{mem:g} GB: too many requests, will retry next run.")
                return 0
            if "capacity" in msg:
                print(f"{ocpus:g} OCPU/{mem:g} GB: out of capacity.")
                continue
            if "limit" in msg or "quota" in msg:
                print(f"{ocpus:g} OCPU/{mem:g} GB: service limit: {e.message}")
                continue
            print(f"Unexpected error {e.status} {e.code}: {e.message}")
            return 1
        print(f"CREATED {NAME}: {ocpus:g} OCPU / {mem:g} GB, id={inst.id}")
        output("shape", f"{ocpus:g} OCPU / {mem:g} GB")
        report(compute, network, compartment, inst, wait=True)
        return 0

    print("All sizes out of capacity this time. Next run will try again.")
    return 0


def report(compute, network, compartment, inst, wait=False):
    output("created", "true")
    output("instance_id", inst.id)
    ip = ""
    deadline = time.time() + (300 if wait else 30)
    while time.time() < deadline:
        try:
            for att in compute.list_vnic_attachments(
                compartment_id=compartment, instance_id=inst.id
            ).data:
                if att.lifecycle_state == "ATTACHED":
                    ip = network.get_vnic(att.vnic_id).data.public_ip or ""
        except oci.exceptions.ServiceError as e:
            print(f"(waiting for IP: {e.status})")
        if ip:
            break
        time.sleep(15)
    output("public_ip", ip or "(not yet assigned - check the OCI console)")


if __name__ == "__main__":
    sys.exit(main())
