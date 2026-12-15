#!/usr/bin/env python3
"""Materializa catálogos de sábado de um ref de publicação local, sem acesso à rede."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import tempfile
from zoneinfo import ZoneInfo

ID_PADRAO = "CID-TRES-LAGOAS-MS"
HASH = re.compile(r"[a-f0-9]{64}")
COMMIT = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")
FUSOS = {"MS": "America/Campo_Grande", "SP": "America/Sao_Paulo"}
TIPOS = {
    "catalogo_base": "CATALOGO_BASE_PANFLETOS3L",
    "ofertas_ativas": "OFERTAS_ATIVAS_PANFLETOS3L",
}
TIPO_M = "MANIFESTO_CATALOGO_PANFLETOS3L"
NOMES = ("manifesto_catalogo.json", *(f"{p}.json" for p in TIPOS))
LIMITE_M = 512_000
LIMITE_C = 32_000_000
METADADOS = {"canal", "sabado_local", "publicado_em", "commit_fonte", "primeiro_sabado_local"}


class Invalido(ValueError):
    pass


@dataclass(frozen=True)
class Cidade:
    id: str
    uf: str

    @property
    def origem(self):
        return "" if self.id == ID_PADRAO else f"cidades/{self.id.lower()}/"

    @property
    def destino(self):
        return f"semanal/{self.id.lower()}/"

    @property
    def fuso(self):
        return ZoneInfo(FUSOS[self.uf])


def git(repo: Path, *args, vazio=False):
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, check=False, timeout=90)
    if p.returncode:
        if vazio:
            return None
        raise Invalido(f"Falha no Git ({' '.join(args[:2])}): {p.stderr.decode(errors='replace').strip()}")
    return p.stdout


def sha_ref(repo, ref):
    if not ref or ref.startswith("-"):
        raise Invalido("Ref Git inválido.")
    sha = git(repo, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()
    if not COMMIT.fullmatch(sha):
        raise Invalido("Ref Git não resolveu um commit.")
    return sha


def blob(repo, sha, caminho, limite, *, opcional=False):
    ref = sha + ":" + caminho
    n = git(repo, "cat-file", "-s", ref, vazio=opcional)
    if n is None:
        return None
    if not 0 < int(n) <= limite:
        raise Invalido(f"Blob fora do limite: {caminho}.")
    saida = git(repo, "cat-file", "blob", ref)
    if len(saida) != int(n):
        raise Invalido(f"Blob alterado durante leitura: {caminho}.")
    return saida


def json_obj(payload, rotulo):
    obj = json.loads(payload)
    if not isinstance(obj, dict):
        raise Invalido(f"Objeto JSON inválido: {rotulo}.")
    return obj


def indice(repo, sha):
    doc = json_obj(blob(repo, sha, "cidades.json", LIMITE_M), "cidades.json")
    if type(doc.get("versao")) is not int or doc["versao"] != 1 or not isinstance(doc.get("cidades"), list):
        raise Invalido("Formato inválido em cidades.json.")
    vistos, saida, sem_fuso = set(), {}, []
    for c in doc["cidades"]:
        if not isinstance(c, dict):
            raise Invalido("Entrada inválida em cidades.json.")
        cid, uf = c.get("id"), c.get("uf")
        if (not isinstance(cid, str) or len(cid) > 90
                or not re.fullmatch(r"CID-[A-Z0-9]+(?:-[A-Z0-9]+)*-[A-Z]{2}", cid)
                or not isinstance(uf, str) or cid.rsplit("-", 1)[-1] != uf or cid in vistos):
            raise Invalido("Identidade incompatível ou repetida em cidades.json.")
        vistos.add(cid)
        if c.get("ativa") is True and c.get("catalogo_publicado") is True:
            if uf not in FUSOS:
                sem_fuso.append(cid)
            else:
                saida[cid] = Cidade(cid, uf)
    return saida, sem_fuso


def ler_horario(s):
    if not isinstance(s, str):
        raise Invalido("Carimbo de publicação inválido.")
    instante = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if instante.tzinfo is None or instante.utcoffset() is None:
        raise Invalido("Carimbo sem fuso horário.")
    return instante.astimezone(timezone.utc)


def metadados_referencias(m, cidade):
    if (m.get("tipo") != TIPO_M or str(m.get("versao")) != "1.0"
            or m.get("ambiente_id") != cidade.id or m.get("uf") != cidade.uf
            or not isinstance(m.get("arquivos"), dict)):
        raise Invalido("Manifesto não pertence à cidade ou ao formato esperado.")
    for chave in TIPOS:
        meta = m["arquivos"].get(chave)
        if not isinstance(meta, dict):
            raise Invalido(f"Manifesto sem {chave}.")
        h, n, caminho = (meta.get("sha256"), meta.get("tamanho_bytes"), meta.get("caminho"))
        if (caminho != chave + ".json" or not isinstance(h, str) or not HASH.fullmatch(h)
                or type(n) is not int or not 0 < n <= LIMITE_C):
            raise Invalido(f"Referência inválida de {chave}.")
        yield chave, caminho, h, n


def validar_arquivo(bruto, cidade, chave, h, n):
    if len(bruto) != n or sha256(bruto).hexdigest() != h:
        raise Invalido(f"Hash ou tamanho divergente: {chave}.")
    doc = json_obj(bruto, chave)
    if (doc.get("tipo") != TIPOS[chave] or doc.get("ambiente_id") != cidade.id
            or doc.get("uf") != cidade.uf or not isinstance(doc.get("produtos"), list)
            or any(not isinstance(p, dict) for p in doc["produtos"])):
        raise Invalido(f"Identidade ou formato divergente: {chave}.")


def material(repo, sha, cidade, prefixo, manifesto_bruto):
    manifesto = json_obj(manifesto_bruto, cidade.id)
    saida = {}
    for chave, nome, h, n in metadados_referencias(manifesto, cidade):
        bruto = blob(repo, sha, prefixo + nome, n)
        validar_arquivo(bruto, cidade, chave, h, n)
        saida[nome] = bruto
    return manifesto, saida


def historia(repo, ref, cidade, sabado=None, *, primeira=False):
    # Primeira linha: estado visível no ref oficial, não commits internos de branches.
    logs = git(repo, "log", "--first-parent", "--full-history", "--format=%H%x09%cI", *((["--reverse"] if primeira else []) + [ref]),
               "--", "cidades.json", *(cidade.origem + n for n in NOMES)).decode().splitlines()
    for linha in logs:
        sha, carimbo = linha.split("\t", 1)
        publicado = ler_horario(carimbo)
        if sabado is None or publicado.astimezone(cidade.fuso).date() == sabado:
            yield sha, publicado


def medir_existente(repo, ref, cidade):
    bruto = blob(repo, ref, cidade.destino + NOMES[0], LIMITE_M, opcional=True)
    if bruto is None:
        return None
    doc, _ = material(repo, ref, cidade, cidade.destino, bruto)
    origem = doc.get("commit_fonte")
    carimbo = ler_horario(doc.get("publicado_em"))
    if doc.get("canal") == "estreia":
        dia = carimbo.astimezone(cidade.fuso).date()
        primeiro = dia + timedelta(days=(5 - dia.weekday()) % 7)
        if (dia.weekday() == 5 or "sabado_local" in doc or not isinstance(origem, str)
                or not COMMIT.fullmatch(origem) or doc.get("primeiro_sabado_local") != primeiro.isoformat()):
            raise Invalido("Edição de estreia existente inválida.")
        return dia, carimbo, origem
    if doc.get("canal") == "extra":
        if (not isinstance(origem, str) or not COMMIT.fullmatch(origem)
                or "sabado_local" in doc or "primeiro_sabado_local" in doc):
            raise Invalido("Edição extra existente inválida.")
        return carimbo.astimezone(cidade.fuso).date(), carimbo, origem
    sabado = date.fromisoformat(doc.get("sabado_local", ""))
    if (doc.get("canal") != "semanal" or not isinstance(origem, str) or not COMMIT.fullmatch(origem)
            or sabado.weekday() != 5 or carimbo.astimezone(cidade.fuso).date() != sabado):
        raise Invalido("Snapshot existente inválido: nenhuma substituição automática.")
    return sabado, carimbo, origem


def habilitada_ao_publicar(repo, sha, cidade):
    if sha is None or blob(repo, sha, "cidades.json", LIMITE_M, opcional=True) is None:
        return False
    cadastradas, _ = indice(repo, sha)
    return cidade.id in cadastradas


def mudou_no_commit(repo, sha, cidade):
    if not habilitada_ao_publicar(repo, sha, cidade):
        return False
    anterior = git(repo, "rev-parse", "--verify", sha + "^1", vazio=True)
    if anterior is None:
        return True
    anterior = anterior.decode().strip()
    if not habilitada_ao_publicar(repo, anterior, cidade):
        return True
    caminhos = [cidade.origem + n for n in NOMES]
    return bool(git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", anterior,
                    sha, "--", *caminhos).strip())


def preparar(repo, ref, cidade, sabado, agora):
    existente = medir_existente(repo, ref, cidade)
    if existente and existente[0] > sabado:
        return "JÁ EXISTE SÁBADO MAIS RECENTE", None
    ignorados = []
    for sha, publicado in historia(repo, ref, cidade, sabado):
        if publicado > agora:
            continue
        if existente:
            if sha == existente[2]:
                return "SEM ALTERAÇÃO", None
            if publicado < existente[1]:
                continue
            # Também impede substituir por estados concorrentes ou mais antigos.
            if git(repo, "merge-base", "--is-ancestor", existente[2], sha, vazio=True) is None:
                continue
        try:
            if not mudou_no_commit(repo, sha, cidade):
                continue
            bruto = blob(repo, sha, cidade.origem + NOMES[0], LIMITE_M)
            manifesto, partes = material(repo, sha, cidade, cidade.origem, bruto)
            if manifesto.get("publico_ofertas", "automatico") != "automatico":
                continue
            if not tem_oferta_vigente(partes, cidade, agora):
                raise Invalido("Edição sem ofertas ainda vigentes.")
            if METADADOS & manifesto.keys():
                raise Invalido("Origem já contém metadados semanais.")
        except (ValueError, UnicodeError) as e:
            ignorados.append(f"{sha[:12]}: {e}")
            continue
        manifesto.pop("publico_ofertas", None)
        manifesto.update(canal="semanal", sabado_local=sabado.isoformat(),
                        publicado_em=publicado.isoformat().replace("+00:00", "Z"),
                        commit_fonte=sha)
        partes[NOMES[0]] = (json.dumps(manifesto, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
        return f"PRONTO {sha[:12]} ({sabado})", partes
    detalhe = ("; " + " | ".join(ignorados[:3])) if ignorados else ""
    return "SEM PUBLICAÇÃO VÁLIDA NESTE SÁBADO" + detalhe, None


def candidato(repo, sha, cidade):
    bruto = blob(repo, sha, cidade.origem + NOMES[0], LIMITE_M)
    manifesto, partes = material(repo, sha, cidade, cidade.origem, bruto)
    if METADADOS & manifesto.keys():
        raise Invalido("Origem já contém metadados semanais.")
    if manifesto.get("publico_ofertas", "automatico") not in ("automatico", "premium"):
        raise Invalido("Público não reconhecido no catálogo de origem.")
    return manifesto, partes


def tem_oferta_vigente(partes, cidade, agora):
    from math import isfinite
    doc = json_obj(partes[NOMES[-1]], NOMES[-1])
    local = agora.astimezone(cidade.fuso)
    def valida(o):
        try:
            valor = float(o["preco"])
            validade = o["validade"]
            if len(validade) == 10:
                return isfinite(valor) and valor > 0 and date.fromisoformat(validade) >= local.date()
            fim = datetime.fromisoformat(validade.replace("Z", "+00:00"))
            if fim.tzinfo is None:
                fim = fim.replace(tzinfo=cidade.fuso)
            return isfinite(valor) and valor > 0 and fim >= local
        except (ValueError, TypeError, KeyError, AttributeError):
            return False
    for produto in doc["produtos"]:
        precos = produto.get("precos_lojas")
        if not isinstance(precos, dict):
            continue
        for oferta in precos.values():
            if isinstance(oferta, dict):
                if valida(oferta):
                    return True
                extras = oferta.get("ofertas_adicionais")
                if isinstance(extras, list) and any(valida(x) for x in extras):
                    return True
    # O exportador também pode trazer o formato normalizado.
    normalizadas = doc.get("ofertas_normalizadas")
    ids = {str(x.get("id", "")).strip().upper() for x in doc["produtos"]}
    return isinstance(normalizadas, list) and any(
        isinstance(x, dict) and str(x.get("id_mestre", "")).strip().upper() in ids
        and str(x.get("loja", "")).strip() and valida(x) for x in normalizadas)


def primeira_janela(repo, ref, cidade, agora):
    if cidade.id == ID_PADRAO:
        return None
    for sha, publicado in historia(repo, ref, cidade, primeira=True):
        if publicado > agora or not mudou_no_commit(repo, sha, cidade):
            continue
        try:
            _, partes = candidato(repo, sha, cidade)
            if not json_obj(partes[NOMES[-1]], NOMES[-1])["produtos"]:
                continue
        except (ValueError, UnicodeError):
            continue
        dia = publicado.astimezone(cidade.fuso).date()
        return dia, dia + timedelta(days=(5 - dia.weekday()) % 7)
    return None


def fechar(manifesto, partes, sha, publicado, **canal):
    manifesto.pop("publico_ofertas", None)
    manifesto.update(publicado_em=publicado.isoformat().replace("+00:00", "Z"),
                     commit_fonte=sha, **canal)
    partes[NOMES[0]] = (json.dumps(manifesto, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    return partes


def preparar_estreia(repo, ref, cidade, agora):
    existente = medir_existente(repo, ref, cidade)
    if existente:
        atual = json_obj(blob(repo, ref, cidade.destino + NOMES[0], LIMITE_M), cidade.id)
        if atual["canal"] != "estreia":
            return "EDIÇÃO REGULAR OU EXTRA JÁ PUBLICADA", None
        dia_inicio = existente[0]
        primeiro = date.fromisoformat(atual["primeiro_sabado_local"])
    else:
        janela = primeira_janela(repo, ref, cidade, agora)
        if janela is None:
            return "SEM JANELA DE ESTREIA", None
        dia_inicio, primeiro = janela
    hoje = agora.astimezone(cidade.fuso).date()
    if hoje >= primeiro:
        return "JANELA DE ESTREIA ENCERRADA", None
    for sha, publicado in historia(repo, ref, cidade):
        dia = publicado.astimezone(cidade.fuso).date()
        if publicado > agora or not dia_inicio <= dia < primeiro:
            continue
        if existente and publicado <= existente[1]:
            continue
        try:
            if not mudou_no_commit(repo, sha, cidade):
                continue
            manifesto, partes = candidato(repo, sha, cidade)
            if manifesto.get("publico_ofertas", "automatico") != "automatico":
                continue
            if not tem_oferta_vigente(partes, cidade, agora):
                continue
        except (ValueError, UnicodeError):
            continue
        return f"ESTREIA ATUALIZADA {sha[:12]} (até {primeiro}, exclusivo)", fechar(
            manifesto, partes, sha, publicado, canal="estreia", primeiro_sabado_local=primeiro.isoformat())
    return "SEM ATUALIZAÇÃO VIGENTE PARA A ESTREIA", None


def preparar_extra(repo, ref, cidade, agora, autorizado):
    atual, partes = candidato(repo, ref, cidade)
    # O catálogo da cidade precisa permanecer byte a byte igual ao aprovado.
    manifesto, _ = candidato(repo, autorizado, cidade)
    if manifesto != atual or not habilitada_ao_publicar(repo, autorizado, cidade):
        raise Invalido("A edição aprovada mudou ou não é da cidade ativa. Revise o catálogo.")
    if git(repo, "merge-base", "--is-ancestor", autorizado, ref, vazio=True) is None:
        raise Invalido("O commit aprovado não está no histórico oficial.")
    existente = medir_existente(repo, ref, cidade)
    if existente and agora <= existente[1]:
        raise Invalido("Já existe uma edição publicada neste instante ou posterior.")
    if not tem_oferta_vigente(partes, cidade, agora):
        raise Invalido("O catálogo aprovado não contém ofertas com preço e validade vigente.")
    if existente:
        salvo = json_obj(blob(repo, ref, cidade.destino + NOMES[0], LIMITE_M), cidade.id)
        if salvo["arquivos"] == atual["arquivos"]:
            return "O MESMO CONTEÚDO JÁ ESTÁ DISPONÍVEL PARA TODOS", None
        primeiro = (date.fromisoformat(salvo["primeiro_sabado_local"])
                    if salvo["canal"] == "estreia" else None)
    else:
        janela = primeira_janela(repo, ref, cidade, agora)
        primeiro = janela[1] if janela else None
    if primeiro and agora.astimezone(cidade.fuso).date() < primeiro:
        canal = {"canal":"estreia", "primeiro_sabado_local":primeiro.isoformat()}
    else:
        canal = {"canal":"extra"}
    # Usar HEAD (oficial, com mesmos bytes) como ancestral do próximo sábado.
    return f"EDIÇÃO PARA TODOS PRONTA {ref[:12]}", fechar(atual, partes, ref, agora, **canal)


def trocar_arquivo(path, payload):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix="." + path.name + ".", delete=False) as arq:
        nome = Path(arq.name)
        try:
            arq.write(payload)
            arq.close()
            nome.replace(path)
        finally:
            nome.unlink(missing_ok=True)


def rodar(repo, ref, data, cidades, aplicar=False, agora=None, apenas_hoje=False, estreias=False, todos=None):
    agora = agora or datetime.now(timezone.utc)
    ponta = sha_ref(repo, ref)
    if aplicar:
        # Não sobrescreve edições locais, nem escreve sobre um checkout alternativo.
        if sha_ref(repo, "HEAD") != ponta:
            raise Invalido("Para aplicar, faça checkout do ref de publicação exato, em clone limpo.")
        if git(repo, "status", "--porcelain", "--untracked-files=all", "--", "semanal"):
            raise Invalido("Há alterações não gravadas em semanal/. Nada foi escrito.")
        if (repo / "semanal").is_symlink():
            raise Invalido("Destino semanal não pode ser um link simbólico.")
    if git(repo, "rev-parse", "--is-shallow-repository").strip() != b"false":
        raise Invalido("Clone raso: use histórico completo antes de procurar um sábado.")
    if todos is not None and (not COMMIT.fullmatch(todos) or len(cidades) != 1):
        raise Invalido("Para enviar a todos, informe uma única cidade e o SHA completo aprovado.")
    registro, ignoradas = indice(repo, ponta)
    if cidades and set(cidades) - registro.keys():
        raise Invalido("Cidade selecionada não está publicada com fuso compatível no ref.")
    para_gravar, relatorio = {}, {}
    for cid in (list(dict.fromkeys(cidades)) if cidades else sorted(registro)):
        cidade = registro[cid]
        hoje_local = agora.astimezone(cidade.fuso).date()
        if apenas_hoje and hoje_local.weekday() != 5:
            relatorio[cid] = "FORA DO SÁBADO LOCAL"
            continue
        sabado = data or (hoje_local - timedelta(days=(hoje_local.weekday() - 5) % 7))
        if sabado.weekday() != 5 or sabado > hoje_local:
            raise Invalido("Use uma data de sábado não futura no horário da cidade.")
        if todos:
            status, partes = preparar_extra(repo, ponta, cidade, agora, todos)
        elif estreias:
            status, partes = preparar_estreia(repo, ponta, cidade, agora)
        else:
            status, partes = preparar(repo, ponta, cidade, sabado, agora)
        relatorio[cid] = status
        if partes is not None:
            destino = repo / cidade.destino
            if aplicar:
                if destino.is_symlink() or any((destino / n).is_symlink() for n in NOMES):
                    raise Invalido(f"Destino inválido: {cidade.destino}.")
                for n in NOMES:
                    # Protege também arquivos locais que git status omite por .gitignore.
                    if ((destino / n).exists() and git(repo, "cat-file", "-e",
                            ponta + ":" + cidade.destino + n, vazio=True) is None):
                        raise Invalido(f"Arquivo local não versionado: {cidade.destino + n}.")
            para_gravar[destino] = partes
    for cid in ignoradas:
        relatorio[cid] = "IGNORADA: FUSO NÃO CONFIGURADO"
    if aplicar:
        for destino, partes in para_gravar.items():
            destino.mkdir(parents=True, exist_ok=True)
            # Os três arquivos só devem ser enviados em um único commit verificado.
            for n in (*NOMES[1:], NOMES[0]):
                trocar_arquivo(destino / n, partes[n])
    return relatorio, len(para_gravar)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--repo", type=Path, required=True, help="Clone completo do repositório de dados.")
    p.add_argument("--ref", default="origin/main", help="Ref local já sincronizado do ramo publicado.")
    modo_data = p.add_mutually_exclusive_group()
    modo_data.add_argument("--data", type=date.fromisoformat, help="Sábado de interesse; padrão: último sábado local.")
    modo_data.add_argument("--apenas-hoje", action="store_true", help="Só considera cidades que estão no sábado local; ideal para o publicador regular.")
    modo_data.add_argument("--estreias", action="store_true", help="Atualiza a edição das cidades novas até o primeiro sábado.")
    modo_data.add_argument("--todos", metavar="COMMIT", help="Replica para todos a edição aprovada de uma cidade.")
    p.add_argument("--cidade", action="append", default=[], help="ID publicado. Pode repetir esta opção.")
    p.add_argument("--aplicar", action="store_true", help="Grava somente no clone; não cria commit nem faz push.")
    args = p.parse_args()
    try:
        repo = args.repo.resolve()
        raiz = Path(git(repo, "rev-parse", "--show-toplevel").decode().strip()).resolve()
        if repo != raiz:
            raise Invalido("--repo deve apontar para a raiz do clone.")
        dados, n = rodar(repo, args.ref, args.data, args.cidade, args.aplicar, apenas_hoje=args.apenas_hoje, estreias=args.estreias, todos=args.todos)
    except (ValueError, OSError, subprocess.TimeoutExpired) as e:
        p.exit(2, f"ERRO: {e}\n")
    print("GRAVAÇÃO LOCAL" if args.aplicar else "SIMULAÇÃO — não gravou arquivos")
    for cidade, status in dados.items():
        print(f"{cidade} | {status}")
    print(f"Snapshots {'gravados' if args.aplicar else 'preparáveis'}: {n}. Nenhuma publicação remota.")


if __name__ == "__main__":
    main()
