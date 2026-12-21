#!/usr/bin/env python3
"""Importa a biblioteca de POPs (minutas) para dentro do repo.

Uso:
    python3 scripts/importar_pops.py <pasta-fonte> [--destino pops]

A pasta-fonte é a que contém `protocolos-<area>-pop.md` e as pastas
`pop-<area>/` com os .docx individuais (entrega dos POPs). O script:

- copia só os Markdown essenciais para `pops/<area>.md` (a biblioteca
  embutida que vai na imagem Docker — ver Dockerfile `COPY pops`);
- gera `pops/indice.json` com, por área, a lista de documentos Word
  (checklists e modelos/formulários) — só os NOMES, sem copiar .docx.

Rode de novo sempre que os POPs forem revisados (ex.: após a validação
do responsável técnico) e confira o diff antes de commitar. Os textos
continuam sendo minutas aguardando validação do RT até a assinatura
da versão 1.0 — o sistema exibe esse status.
"""
import argparse
import json
import os
import shutil
import sys

# slug no sistema -> (rótulo, arquivo-fonte, pasta dos .docx)
AREAS = [
    ("implantodontia", "Implantodontia"),
    ("dentistica", "Dentística / clínica geral"),
    ("endodontia", "Endodontia"),
    ("periodontia", "Periodontia"),
    ("protese", "Prótese"),
    ("ortodontia", "Ortodontia"),
    ("odontopediatria", "Odontopediatria"),
    ("cirurgia-oral", "Cirurgia oral menor"),
    ("estomatologia", "Estomatologia / câncer bucal"),
    ("dtm", "DTM / dor orofacial"),
    ("radiologia", "Radiologia"),
    ("biosseguranca", "Biossegurança / esterilização / resíduos"),
    ("urgencias", "Urgências / emergências"),
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fonte", help="pasta com protocolos-*-pop.md e pop-*/")
    parser.add_argument("--destino", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "..", "pops"))
    args = parser.parse_args()
    destino = os.path.abspath(args.destino)
    os.makedirs(destino, exist_ok=True)
    indice = {"status": "minuta aguardando validação do responsável "
                        "técnico (RT)", "areas": {}}
    faltando = []
    for slug, rotulo in AREAS:
        origem = os.path.join(args.fonte, f"protocolos-{slug}-pop.md")
        if not os.path.isfile(origem):
            faltando.append(origem)
            continue
        shutil.copyfile(origem, os.path.join(destino, f"{slug}.md"))
        pasta_docx = os.path.join(args.fonte, f"pop-{slug}")
        documentos = sorted(os.listdir(pasta_docx)) \
            if os.path.isdir(pasta_docx) else []
        documentos = [d for d in documentos if d.endswith(".docx")]
        indice["areas"][slug] = {
            "rotulo": rotulo,
            "arquivo": f"{slug}.md",
            "documentos_word": documentos,
            "modelos_word": [d for d in documentos if "-modelo-" in d],
            "checklists_word": [d for d in documentos
                                if "checklist" in d],
        }
        print(f"{slug}: {os.path.getsize(origem)} bytes, "
              f"{len(documentos)} documentos Word indexados")
    with open(os.path.join(destino, "indice.json"), "w",
              encoding="utf-8") as fh:
        json.dump(indice, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    if faltando:
        print("FALTANDO:", *faltando, sep="\n  ", file=sys.stderr)
        return 1
    print(f"OK: {len(indice['areas'])} áreas em {destino}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
