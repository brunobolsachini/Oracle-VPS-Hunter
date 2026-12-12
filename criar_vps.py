import os
import sys
import urllib.request
import urllib.parse
import oci

SUBNET_ID = "ocid1.subnet.oc1.sa-saopaulo-1.aaaaaaaajt7jyqe7xi4q7u4nwoyu6657cujya2kbb4qocgfoo2ovngrgdbwa"
INSTANCE_NAME = "instance-bolsachini"
SSH_PUBLIC_KEY = os.environ["SSH_PUBLIC_KEY"].strip()
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()


def enviar_telegram(mensagem):
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    dados = urllib.parse.urlencode({
        "chat_id": TELEGRAM_CHAT_ID,
        "text": mensagem,
    }).encode("utf-8")
    try:
        urllib.request.urlopen(url, data=dados, timeout=10)
    except Exception as e:
        print(f"Erro ao enviar aviso no Telegram: {e}")


config = oci.config.from_file()
compartment_id = config["tenancy"]

identity = oci.identity.IdentityClient(config)
compute = oci.core.ComputeClient(config)

# 1. Verifica se a instancia ja foi criada
instances = compute.list_instances(compartment_id=compartment_id, display_name=INSTANCE_NAME).data
ativas = [i for i in instances if i.lifecycle_state not in ("TERMINATED", "TERMINATING")]
if ativas:
    msg = f"✅ SUCESSO: A instancia '{INSTANCE_NAME}' ja existe (status: {ativas[0].lifecycle_state}). Pode desativar o workflow!"
    print(msg)
    enviar_telegram(msg)
    sys.exit(0)

# 2. Busca o Availability Domain e a imagem mais recente do Ubuntu 24.04 ARM
ad = identity.list_availability_domains(compartment_id).data[0].name
images = compute.list_images(
    compartment_id=compartment_id,
    operating_system="Canonical Ubuntu",
    operating_system_version="24.04",
    shape="VM.Standard.A1.Flex",
    sort_by="TIMECREATED",
    sort_order="DESC",
).data
image_id = images[0].id

# 3. Tenta criar a VM
details = oci.core.models.LaunchInstanceDetails(
    availability_domain=ad,
    compartment_id=compartment_id,
    display_name=INSTANCE_NAME,
    shape="VM.Standard.A1.Flex",
    shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=2.0, memory_in_gbs=12.0),
    create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=SUBNET_ID, assign_public_ip=True),
    source_details=oci.core.models.InstanceSourceViaImageDetails(image_id=image_id),
    metadata={"ssh_authorized_keys": SSH_PUBLIC_KEY},
)

try:
    resp = compute.launch_instance(details)
    msg = f"🎉 VPS CRIADA COM SUCESSO!\nNome: {INSTANCE_NAME}\nOCID: {resp.data.id}"
    print(msg)
    enviar_telegram(msg)
except oci.exceptions.ServiceError as e:
    if "Out of host capacity" in str(e.message) or e.status in (429, 500):
        msg = f"⏳ Sem vaga no momento ({e.status}): {e.message}"
        print(msg)
        enviar_telegram(msg)
    else:
        msg = f"❌ Erro inesperado: {e.message}"
        print(msg)
        enviar_telegram(msg)
        sys.exit(1)
