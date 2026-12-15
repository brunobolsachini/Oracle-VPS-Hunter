"""Provisionamento e auto-upgrade de VM Always Free ARM na OCI."""

from __future__ import annotations

import os
import random
import sys
import time
import urllib.parse
import urllib.request

import oci

SUBNET_ID = "ocid1.subnet.oc1.sa-saopaulo-1.aaaaaaaajt7jyqe7xi4q7u4nwoyu6657cujya2kbb4qocgfoo2ovngrgdbwa"
INSTANCE_NAME = "instance-bolsachini"
SHAPE = "VM.Standard.A1.Flex"

FREE_TIER_MAX_OCPUS = 2.0
FREE_TIER_MAX_MEMORY_GB = 12.0
TARGET_OCPUS = float(os.environ.get("TARGET_OCPUS", "2.0"))
TARGET_MEMORY_GB = float(os.environ.get("TARGET_MEMORY_GB", "12.0"))

# Escada Always Free ARM: do maior para o menor na criacao e no auto-upgrade
SHAPE_TIERS: list[tuple[float, float]] = [
    (2.0, 12.0),
    (1.0, 6.0),
    (1.0, 4.0),
    (1.0, 2.0),
    (1.0, 1.0),
]

MAX_RUN_SECONDS = int(os.environ.get("MAX_RUN_SECONDS", "900"))
ROUND_PAUSE_SECONDS = int(os.environ.get("ROUND_PAUSE_SECONDS", "90"))
TIER_PAUSE_SECONDS = int(os.environ.get("TIER_PAUSE_SECONDS", "90"))
RATE_LIMIT_BASE_SECONDS = int(os.environ.get("RATE_LIMIT_BASE_SECONDS", "90"))
RATE_LIMIT_MAX_SECONDS = int(os.environ.get("RATE_LIMIT_MAX_SECONDS", "300"))
JITTER_MAX_SECONDS = int(os.environ.get("JITTER_MAX_SECONDS", "10"))

FATAL_ERROR_CODES = {
    "notauthenticated",
    "notauthorizedornotfound",
    "notauthorized",
    "invalidparameter",
    "missingparameter",
    "cannotparserequest",
}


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


def tempo_restante(inicio: float) -> float:
    """Retorna segundos restantes na janela de execucao."""
    return max(0.0, MAX_RUN_SECONDS - (time.monotonic() - inicio))


def dormir_com_jitter(base_seconds: int, inicio: float, usar_jitter: bool = True) -> bool:
    """Dorme base_seconds (+ jitter opcional) se houver tempo na janela. Retorna False se acabou."""
    extra = random.randint(0, JITTER_MAX_SECONDS) if usar_jitter and JITTER_MAX_SECONDS > 0 else 0
    total = base_seconds + extra
    if tempo_restante(inicio) <= total + 2:
        return False
    time.sleep(total)
    return True


def listar_a1_ativas(compute: oci.core.ComputeClient, compartment_id: str) -> list[oci.core.models.Instance]:
    """Lista todas as instancias VM.Standard.A1.Flex nao terminadas no compartment."""
    instances = oci.pagination.list_call_get_all_results(
        compute.list_instances,
        compartment_id,
    ).data
    return [
        inst
        for inst in instances
        if inst.shape == SHAPE and inst.lifecycle_state not in ("TERMINATED", "TERMINATING")
    ]


def calcular_uso_a1(
    ativas: list[oci.core.models.Instance], ignorar_id: str | None = None
) -> tuple[float, float]:
    """Soma OCPUs e memoria RAM atualmente consumidos pelas instancias A1 ativas."""
    ocpus = 0.0
    mem = 0.0
    for inst in ativas:
        if ignorar_id and inst.id == ignorar_id:
            continue
        cfg = getattr(inst, "shape_config", None)
        if cfg:
            ocpus += float(cfg.ocpus or 0.0)
            mem += float(cfg.memory_in_gbs or 0.0)
    return ocpus, mem


def cabe_no_free_tier(
    ativas: list[oci.core.models.Instance],
    ocpus: float,
    mem_gb: float,
    ignorar_id: str | None = None,
) -> bool:
    """Garante que criar/atualizar para (ocpus, mem_gb) nao ultrapasse o Always Free."""
    usado_cpu, usado_mem = calcular_uso_a1(ativas, ignorar_id=ignorar_id)
    return (usado_cpu + ocpus) <= FREE_TIER_MAX_OCPUS and (usado_mem + mem_gb) <= FREE_TIER_MAX_MEMORY_GB


def buscar_imagem_ubuntu_arm(compute: oci.core.ComputeClient, compartment_id: str) -> str:
    """Busca a build mais recente do Canonical Ubuntu 24.04 aarch64 ordenando por display_name."""
    images = oci.pagination.list_call_get_all_results(
        compute.list_images,
        compartment_id,
        operating_system="Canonical Ubuntu",
        operating_system_version="24.04",
        shape=SHAPE,
    ).data
    disponiveis = [
        img for img in images if getattr(img, "lifecycle_state", "AVAILABLE") in (None, "AVAILABLE")
    ] or images
    aarch64 = [img for img in disponiveis if "aarch64" in (img.display_name or "").lower()]
    standard = [img for img in aarch64 if "minimal" not in (img.display_name or "").lower()]
    candidates = sorted(standard or aarch64 or disponiveis, key=lambda i: i.display_name or "", reverse=True)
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


def erro_fatal(exc: oci.exceptions.ServiceError) -> bool:
    """Retorna True apenas para erros definitivos de autenticacao, permissao ou parametros."""
    code = (exc.code or "").lower()
    return code in FATAL_ERROR_CODES


def eh_rate_limit(exc: oci.exceptions.ServiceError) -> bool:
    """Identifica erro HTTP 429 / TooManyRequests."""
    return exc.status == 429 or (exc.code or "").lower() == "toomanyrequests"


def aguardar_rate_limit(streak: int, inicio: float) -> tuple[int, bool]:
    """Aplica backoff exponencial com jitter para 429. Retorna (novo_streak, pode_continuar)."""
    streak += 1
    espera = min(RATE_LIMIT_MAX_SECONDS, RATE_LIMIT_BASE_SECONDS * (2 ** (streak - 1)))
    print(f"Rate limit (429). Backoff de {espera}s...", flush=True)
    return streak, dormir_com_jitter(espera, inicio)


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


def executar_auto_upgrade(
    compute: oci.core.ComputeClient,
    compartment_id: str,
    instancia: oci.core.models.Instance,
    inicio: float,
) -> int:
    """Tenta subir gradualmente uma instancia A1 ativa ate TARGET_OCPUS / TARGET_MEMORY_GB."""
    cfg = getattr(instancia, "shape_config", None)
    cur_cpu = float(cfg.ocpus) if cfg and cfg.ocpus else 0.0
    cur_mem = float(cfg.memory_in_gbs) if cfg and cfg.memory_in_gbs else 0.0

    if cur_cpu >= TARGET_OCPUS and cur_mem >= TARGET_MEMORY_GB:
        msg = (
            f"✅ SUCESSO: A instancia '{instancia.display_name}' ja esta na meta "
            f"({cur_cpu:.0f} OCPU / {cur_mem:.0f} GB RAM, status: {instancia.lifecycle_state}). "
            f"Pode desativar o workflow e o cron-job.org!"
        )
        print(msg, flush=True)
        enviar_telegram(msg)
        return 0

    print(
        f"Instancia '{instancia.display_name}' ativa com {cur_cpu:.0f}c/{cur_mem:.0f}g "
        f"(meta: {TARGET_OCPUS:.0f}c/{TARGET_MEMORY_GB:.0f}g). Iniciando modo auto-upgrade...",
        flush=True,
    )

    rodada = 0
    tentativas = 0
    rate_limit_streak = 0
    ultimo_erro = "Sem tentativas"
    subiu_nesta_execucao = False

    while tempo_restante(inicio) > 0:
        rodada += 1
        ativas = listar_a1_ativas(compute, compartment_id)
        alvo = next((i for i in ativas if i.id == instancia.id), None)
        if not alvo:
            print("Instancia nao encontrada mais entre as ativas.", flush=True)
            return 1

        cur_cpu = float(alvo.shape_config.ocpus)
        cur_mem = float(alvo.shape_config.memory_in_gbs)
        if cur_cpu >= TARGET_OCPUS and cur_mem >= TARGET_MEMORY_GB:
            break

        if alvo.lifecycle_state not in ("RUNNING", "STOPPED"):
            print(f"Aguardando estado estavel (atual: {alvo.lifecycle_state})...", flush=True)
            if not dormir_com_jitter(ROUND_PAUSE_SECONDS, inicio):
                break
            continue

        degraus_upgrade = [
            (cpu, mem)
            for cpu, mem in SHAPE_TIERS
            if cpu <= TARGET_OCPUS
            and mem <= TARGET_MEMORY_GB
            and (cpu > cur_cpu or (cpu == cur_cpu and mem > cur_mem))
            and cabe_no_free_tier(ativas, cpu, mem, ignorar_id=alvo.id)
        ]
        if not degraus_upgrade:
            msg = (
                f"⚠️ Limite Always Free impede upgrade alem de {cur_cpu:.0f}c/{cur_mem:.0f}g "
                f"considerando outras instancias ativas."
            )
            print(msg, flush=True)
            enviar_telegram(msg)
            return 0

        pular_pausa_rodada = False
        janela_encerrada = False
        for idx, (cpu, mem) in enumerate(degraus_upgrade):
            if tempo_restante(inicio) <= 0:
                janela_encerrada = True
                break

            tentativas += 1
            update_details = oci.core.models.UpdateInstanceDetails(
                shape_config=oci.core.models.UpdateInstanceShapeConfigDetails(
                    ocpus=cpu,
                    memory_in_gbs=mem,
                )
            )
            try:
                compute.update_instance(alvo.id, update_details)
                rate_limit_streak = 0
                subiu_nesta_execucao = True
                if cpu >= TARGET_OCPUS and mem >= TARGET_MEMORY_GB:
                    msg = (
                        f"🚀 UPGRADE FINAL CONCLUIDO!\n"
                        f"Instancia: {alvo.display_name}\n"
                        f"Shape: {SHAPE} ({cpu:.0f} OCPU / {mem:.0f} GB RAM)\n"
                        f"Pode desativar o workflow e o cron-job.org!"
                    )
                    print(msg, flush=True)
                    enviar_telegram(msg)
                    return 0

                msg = (
                    f"📈 UPGRADE PARCIAL REALIZADO!\n"
                    f"Instancia: {alvo.display_name}\n"
                    f"De {cur_cpu:.0f}c/{cur_mem:.0f}g para {cpu:.0f}c/{mem:.0f}g. "
                    f"Continuarei tentando chegar em {TARGET_OCPUS:.0f}c/{TARGET_MEMORY_GB:.0f}g."
                )
                print(msg, flush=True)
                enviar_telegram(msg)
                cur_cpu, cur_mem = cpu, mem
                break
            except oci.exceptions.ServiceError as exc:
                ultimo_erro = f"{exc.status} ({exc.code}): {exc.message}"
                print(f"[Upgrade R{rodada} | {cpu:.0f}c/{mem:.0f}g] {ultimo_erro}", flush=True)
                if erro_fatal(exc):
                    enviar_telegram(f"❌ Erro inesperado no upgrade ({cpu:.0f}c/{mem:.0f}g): {ultimo_erro}")
                    return 1
                if eh_rate_limit(exc):
                    rate_limit_streak, pode_continuar = aguardar_rate_limit(rate_limit_streak, inicio)
                    if not pode_continuar:
                        janela_encerrada = True
                        break
                    if idx == len(degraus_upgrade) - 1:
                        pular_pausa_rodada = True
                    continue
                rate_limit_streak = 0
            except (oci.exceptions.RequestException, OSError) as exc:
                rate_limit_streak = 0
                ultimo_erro = f"Conexao: {exc}"
                print(f"[Upgrade R{rodada} | {cpu:.0f}c/{mem:.0f}g] {ultimo_erro}", flush=True)

            if idx < len(degraus_upgrade) - 1:
                if not dormir_com_jitter(TIER_PAUSE_SECONDS, inicio):
                    janela_encerrada = True
                    break

        if janela_encerrada:
            break
        if not pular_pausa_rodada and not dormir_com_jitter(ROUND_PAUSE_SECONDS, inicio):
            break

    if not subiu_nesta_execucao:
        resumo = (
            f"⏳ Upgrade em espera ({MAX_RUN_SECONDS // 60} min): "
            f"VM ativa em {cur_cpu:.0f}c/{cur_mem:.0f}g (meta {TARGET_OCPUS:.0f}c/{TARGET_MEMORY_GB:.0f}g).\n"
            f"{rodada} rodada(s), {tentativas} tentativa(s). Ultimo retorno: {ultimo_erro}"
        )
        print(resumo, flush=True)
        enviar_telegram(resumo)
    return 0


def main() -> int:
    ssh_public_key = os.environ["SSH_PUBLIC_KEY"].strip()
    config = oci.config.from_file()
    compartment_id = config["tenancy"]

    identity = oci.identity.IdentityClient(config)
    compute = oci.core.ComputeClient(config)
    vnet = oci.core.VirtualNetworkClient(config)
    inicio = time.monotonic()

    ativas = listar_a1_ativas(compute, compartment_id)
    if ativas:
        return executar_auto_upgrade(compute, compartment_id, ativas[0], inicio)

    ad = identity.list_availability_domains(compartment_id).data[0].name
    image_id = buscar_imagem_ubuntu_arm(compute, compartment_id)
    print(f"AD: {ad} | Janela maxima: {MAX_RUN_SECONDS}s", flush=True)

    rodada = 0
    tentativas = 0
    rate_limit_streak = 0
    ultimo_erro = "Sem tentativas"

    while tempo_restante(inicio) > 0:
        rodada += 1
        print(f"--- Rodada #{rodada} ---", flush=True)

        ativas = listar_a1_ativas(compute, compartment_id)
        if ativas:
            return executar_auto_upgrade(compute, compartment_id, ativas[0], inicio)

        degraus_validos = [
            (cpu, mem)
            for cpu, mem in SHAPE_TIERS
            if cabe_no_free_tier(ativas, cpu, mem)
        ]
        if not degraus_validos:
            msg = "⚠️ Limite Always Free (2 OCPU / 12 GB) ja utilizado por outras instancias ativas."
            print(msg, flush=True)
            enviar_telegram(msg)
            return 0

        pular_pausa_rodada = False
        janela_encerrada = False
        for idx, (ocpus, mem_gb) in enumerate(degraus_validos):
            if tempo_restante(inicio) <= 0:
                janela_encerrada = True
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
                atingiu_meta = ocpus >= TARGET_OCPUS and mem_gb >= TARGET_MEMORY_GB
                acao = (
                    "Pode desativar o workflow e o cron-job.org!"
                    if atingiu_meta
                    else f"Nas proximas rodadas tentarei auto-upgrade ate {TARGET_OCPUS:.0f}c/{TARGET_MEMORY_GB:.0f}g!"
                )
                msg = (
                    f"🎉 VPS CRIADA COM SUCESSO!\n"
                    f"Nome: {INSTANCE_NAME}\n"
                    f"Shape: {SHAPE} ({ocpus:.0f} OCPU / {mem_gb:.0f} GB RAM)\n"
                    f"OCID: {resp.data.id}{ip_info}\n"
                    f"{acao}"
                )
                print(msg, flush=True)
                enviar_telegram(msg)
                return 0
            except oci.exceptions.ServiceError as exc:
                ultimo_erro = f"{exc.status} ({exc.code}): {exc.message}"
                print(f"[Rodada {rodada} | {ocpus:.0f}c/{mem_gb:.0f}g] {ultimo_erro}", flush=True)
                code_lower = (exc.code or "").lower()
                is_limit_on_larger_tier = code_lower in ("limitexceeded", "quotaexceeded") and idx < len(degraus_validos) - 1
                if erro_fatal(exc) or (code_lower in ("limitexceeded", "quotaexceeded") and not is_limit_on_larger_tier):
                    enviar_telegram(f"❌ Erro inesperado ({ocpus:.0f}c/{mem_gb:.0f}g): {ultimo_erro}")
                    return 1

                if eh_rate_limit(exc):
                    rate_limit_streak, pode_continuar = aguardar_rate_limit(rate_limit_streak, inicio)
                    if not pode_continuar:
                        janela_encerrada = True
                        break
                    if idx == len(degraus_validos) - 1:
                        pular_pausa_rodada = True
                    continue
                rate_limit_streak = 0
            except (oci.exceptions.RequestException, OSError) as exc:
                rate_limit_streak = 0
                ultimo_erro = f"Conexao: {exc}"
                print(f"[Rodada {rodada} | {ocpus:.0f}c/{mem_gb:.0f}g] {ultimo_erro}", flush=True)

            if idx < len(degraus_validos) - 1:
                if not dormir_com_jitter(TIER_PAUSE_SECONDS, inicio):
                    janela_encerrada = True
                    break

        if janela_encerrada:
            break
        if not pular_pausa_rodada and not dormir_com_jitter(ROUND_PAUSE_SECONDS, inicio):
            break

    resumo = (
        f"⏳ Fim da janela ({MAX_RUN_SECONDS // 60} min): "
        f"{rodada} rodada(s), {tentativas} tentativa(s) (2c/12g -> 1c/1g).\n"
        f"Ultimo retorno: {ultimo_erro}"
    )
    print(resumo, flush=True)
    enviar_telegram(resumo)
    return 0


if __name__ == "__main__":
    sys.exit(main())
