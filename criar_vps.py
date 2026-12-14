"""Provisionamento automatico de VM Always Free ARM na OCI com fallback progressivo."""

from __future__ import annotations

import os
import sys
import time
import urllib.parse
import urllib.request

import oci

SUBNET_ID = "ocid1.subnet.oc1.sa-saopaulo-1.aaaaaaaajt7jyqe7xi4q7u4nwoyu6657cujya2kbb4qocgfoo2ovngrgdbwa"
INSTANCE_NAME = "instance-bolsachini"
SHAPE = "VM.Standard.A1.Flex"

# Escada Always Free ARM: tenta do maior para o menor para depois permitir upgrade no console
SHAPE_TIERS: list[tuple[float, float]] = [
    (4.0, 24.0),
    (2.0, 12.0),
    (1.0, 6.0),
    (1.0, 4.0),
    (1.0, 2.0),
    (1.0, 1.0),
]

MAX_RUN_SECONDS = int(os.environ.get("MAX_RUN_SECONDS", "900"))
ROUND_PAUSE_SECONDS = int(os.environ.get("ROUND_PAUSE_SECONDS", "60"))
TIER_PAUSE_SECONDS = int(os.environ.get("TIER_PAUSE_SECONDS", "3"))
RATE_LIMIT_BACKOFF_SECONDS = int(os.environ.get("RATE_LIMIT_BACKOFF_SECONDS", "60"))


def enviar_telegram(mensagem: str) -> None:
    """Envia notificacao para o Telegram se token e chat_id estiverem configurados."""
    token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    dados = urllib.parse.urlencode({"chat_id": chat_id, "text": mensagem}).encode("utf-8")
    try:
        urllib.request.urlopen(url, data=dados, timeout=10)
    except Exception as exc:
        print(f"Erro ao enviar aviso no Telegram: {exc}", flush=True)


def buscar_instancia_ativa(
    compute: oci.core.ComputeClient, compartment_id: str
) -> oci.core.models.Instance | None:
    """Retorna a primeira instancia ativa com INSTANCE_NAME, se existir."""
    instances = compute.list_instances(compartment_id=compartment_id, display_name=INSTANCE_NAME).data
    ativas = [i for i in instances if i.lifecycle_state not in ("TERMINATED", "TERMINATING")]
    return ativas[0] if ativas else None


def buscar_imagem_ubuntu_arm(compute: oci.core.ComputeClient, compartment_id: str) -> str:
    """Busca a imagem Canonical Ubuntu 24.04 aarch64 mais recente para VM.Standard.A1.Flex."""
    images = oci.pagination.list_call_get_all_results(
        compute.list_images,
        compartment_id,
        operating_system="Canonical Ubuntu",
        operating_system_version="24.04",
        shape=SHAPE,
        sort_by="TIMECREATED",
        sort_order="DESC",
    ).data
    aarch64 = [img for img in images if "aarch64" in (img.display_name or "").lower()]
    standard = [img for img in aarch64 if "minimal" not in (img.display_name or "").lower()]
    candidates = standard or aarch64 or images
    if not candidates:
        raise RuntimeError("Nenhuma imagem Canonical Ubuntu 24.04 ARM encontrada.")
    print(f"Imagem selecionada: {candidates[0].display_name}", flush=True)
    return candidates[0].id


def buscar_ip_publico(
    compute: oci.core.ComputeClient,
    vnet: oci.core.VirtualNetworkClient,
    compartment_id: str,
    instance_id: str,
) -> str | None:
    """Tenta obter o IP publico atribuido a instancia recem-criada."""
    for _ in range(6):
        attachments = compute.list_vnic_attachments(compartment_id, instance_id=instance_id).data
        for att in attachments:
            if att.vnic_id:
                vnic = vnet.get_vnic(att.vnic_id).data
                if vnic.public_ip:
                    return vnic.public_ip
        time.sleep(5)
    return None


def erro_tratavel(exc: oci.exceptions.ServiceError) -> bool:
    """Retorna True para falta de capacidade, rate limit ou erros transitorios 5xx."""
    msg = (exc.message or "").lower()
    code = (exc.code or "").lower()
    if exc.status == 429 or code == "toomanyrequests":
        return True
    if "out of host capacity" in msg or "out of capacity" in msg:
        return True
    if exc.status in (500, 502, 503, 504) and code in ("internalerror", "serviceunavailable", "toomanyrequests"):
        return True
    return False


def montar_launch_details(
    compartment_id: str,
    ad: str,
    image_id: str,
    ssh_public_key: str,
    ocpus: float,
    memory_in_gbs: float,
) -> oci.core.models.LaunchInstanceDetails:
    """Monta o payload de criacao da VM para um par (ocpus, memory_in_gbs)."""
    return oci.core.models.LaunchInstanceDetails(
        availability_domain=ad,
        compartment_id=compartment_id,
        display_name=INSTANCE_NAME,
        shape=SHAPE,
        shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
            ocpus=ocpus,
            memory_in_gbs=memory_in_gbs,
        ),
        create_vnic_details=oci.core.models.CreateVnicDetails(
            subnet_id=SUBNET_ID,
            assign_public_ip=True,
        ),
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            source_type="image",
            image_id=image_id,
        ),
        metadata={"ssh_authorized_keys": ssh_public_key},
    )


def main() -> int:
    ssh_public_key = os.environ["SSH_PUBLIC_KEY"].strip()
    config = oci.config.from_file()
    compartment_id = config["tenancy"]

    identity = oci.identity.IdentityClient(config)
    compute = oci.core.ComputeClient(config)
    vnet = oci.core.VirtualNetworkClient(config)

    ativa = buscar_instancia_ativa(compute, compartment_id)
    if ativa:
        msg = (
            f"✅ SUCESSO: A instancia '{INSTANCE_NAME}' ja existe "
            f"(status: {ativa.lifecycle_state}). Pode desativar o workflow e o cron-job.org!"
        )
        print(msg, flush=True)
        enviar_telegram(msg)
        return 0

    ad = identity.list_availability_domains(compartment_id).data[0].name
    image_id = buscar_imagem_ubuntu_arm(compute, compartment_id)
    print(f"AD: {ad} | Janela maxima: {MAX_RUN_SECONDS}s", flush=True)

    inicio = time.monotonic()
    rodada = 0
    tentativas = 0
    ultimo_erro = "Sem tentativas"

    while True:
        rodada += 1
        print(f"--- Rodada #{rodada} ---", flush=True)

        for idx, (ocpus, mem_gb) in enumerate(SHAPE_TIERS):
            if time.monotonic() - inicio >= MAX_RUN_SECONDS:
                break

            tentativas += 1
            details = montar_launch_details(
                compartment_id=compartment_id,
                ad=ad,
                image_id=image_id,
                ssh_public_key=ssh_public_key,
                ocpus=ocpus,
                memory_in_gbs=mem_gb,
            )

            try:
                resp = compute.launch_instance(details)
                public_ip = buscar_ip_publico(compute, vnet, compartment_id, resp.data.id)
                ip_info = f"\nIP Publico: {public_ip}" if public_ip else ""
                msg = (
                    f"🎉 VPS CRIADA COM SUCESSO!\n"
                    f"Nome: {INSTANCE_NAME}\n"
                    f"Shape: {SHAPE} ({ocpus:.0f} OCPU / {mem_gb:.0f} GB RAM)\n"
                    f"OCID: {resp.data.id}{ip_info}\n"
                    f"Pode desativar o workflow e o cron-job.org!"
                )
                print(msg, flush=True)
                enviar_telegram(msg)
                return 0
            except oci.exceptions.ServiceError as exc:
                ultimo_erro = f"{exc.status} ({exc.code}): {exc.message}"
                print(
                    f"[Rodada {rodada} | {ocpus:.0f}c/{mem_gb:.0f}g] {ultimo_erro}",
                    flush=True,
                )
                code_lower = (exc.code or "").lower()
                is_limit_on_larger_tier = code_lower == "limitexceeded" and idx < len(SHAPE_TIERS) - 1
                if not erro_tratavel(exc) and not is_limit_on_larger_tier:
                    msg = f"❌ Erro inesperado ({ocpus:.0f}c/{mem_gb:.0f}g): {ultimo_erro}"
                    enviar_telegram(msg)
                    return 1

                if exc.status == 429 or code_lower == "toomanyrequests":
                    if time.monotonic() - inicio + RATE_LIMIT_BACKOFF_SECONDS >= MAX_RUN_SECONDS:
                        break
                    print(f"Rate limit (429). Aguardando {RATE_LIMIT_BACKOFF_SECONDS}s...", flush=True)
                    time.sleep(RATE_LIMIT_BACKOFF_SECONDS)
                    continue
            except (oci.exceptions.RequestException, OSError) as exc:
                ultimo_erro = f"Conexao: {exc}"
                print(f"[Rodada {rodada} | {ocpus:.0f}c/{mem_gb:.0f}g] {ultimo_erro}", flush=True)

            if idx < len(SHAPE_TIERS) - 1 and time.monotonic() - inicio + TIER_PAUSE_SECONDS < MAX_RUN_SECONDS:
                time.sleep(TIER_PAUSE_SECONDS)

        if time.monotonic() - inicio + ROUND_PAUSE_SECONDS >= MAX_RUN_SECONDS:
            break

        print(f"Fim da rodada #{rodada}. Nova rodada em {ROUND_PAUSE_SECONDS}s...", flush=True)
        time.sleep(ROUND_PAUSE_SECONDS)

    resumo = (
        f"⏳ Fim da janela ({MAX_RUN_SECONDS // 60} min): "
        f"{rodada} rodada(s), {tentativas} tentativa(s) (4c/24g -> 1c/1g).\n"
        f"Ultimo retorno: {ultimo_erro}"
    )
    print(resumo, flush=True)
    enviar_telegram(resumo)
    return 0


if __name__ == "__main__":
    sys.exit(main())
