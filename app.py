import os
import json
import sqlite3
import urllib.parse
from datetime import datetime, date
from typing import Optional, List, Literal

import requests
from fastapi import FastAPI, Request, Form, UploadFile, File, HTTPException, Depends
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from apscheduler.schedulers.background import BackgroundScheduler
from pydantic import BaseModel, Field
from google import genai
from google.genai import types

def load_env():
    if os.path.exists(".env"):
        with open(".env", "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    os.environ.setdefault(k.strip(), v.strip())

load_env()

EMPRESA_NOME = os.getenv("EMPRESA_NOME", "Gestão Predial")
DOMINIO = os.getenv("DOMINIO", "localhost")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "123456")
SECRET_KEY = os.getenv("SECRET_KEY", "chave-secreta-super-segura-2026")
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "")
WHATSAPP_PHONE = os.getenv("WHATSAPP_PHONE", "")
CALLMEBOT_APIKEY = os.getenv("CALLMEBOT_APIKEY", "")
HORA_ALERTA = os.getenv("HORA_ALERTA", "07:00")

DB_PATH = "agenda_predial.db"

app = FastAPI(title=EMPRESA_NOME)
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY)
templates = Jinja2Templates(directory="templates")

ai_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

# ==========================================
# BANCO DE DADOS SQLITE
# ==========================================
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    conn = get_db()
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS postos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        nome TEXT UNIQUE NOT NULL,
        endereco TEXT DEFAULT '',
        observacoes TEXT DEFAULT ''
    );

    CREATE TABLE IF NOT EXISTS funcionarios (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        nome TEXT UNIQUE NOT NULL,
        posto_nome TEXT DEFAULT '',
        cargo TEXT DEFAULT 'Auxiliar de Limpeza',
        tam_uniforme TEXT DEFAULT '',
        tam_calcado TEXT DEFAULT '',
        telefone TEXT DEFAULT ''
    );

    CREATE TABLE IF NOT EXISTS eventos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        categoria TEXT NOT NULL, -- FERIAS, FOLGA, COBERTURA, UNIFORME, PRODUTOS, QUARTEIRIZADA, GERAL
        posto_nome TEXT DEFAULT '',
        funcionario_nome TEXT DEFAULT '',
        cobertura_nome TEXT DEFAULT '',
        empresa_terceira TEXT DEFAULT '',
        titulo TEXT NOT NULL,
        detalhes TEXT DEFAULT '',
        data_inicio TEXT NOT NULL,
        data_fim TEXT DEFAULT '',
        status TEXT DEFAULT 'PENDENTE',
        alerta_dias_antes INTEGER DEFAULT 2,
        ultimo_alerta_enviado TEXT DEFAULT '',
        criado_em TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """)
    conn.commit()
    conn.close()

init_db()

# ==========================================
# SCHEMA ESTRUTURADO MULTIAÇÃO (AGENDAR, CONCLUIR, CADASTRAR, CONSULTAR)
# ==========================================
class NovoEvento(BaseModel):
    categoria: Literal["FERIAS", "FOLGA", "COBERTURA", "UNIFORME", "PRODUTOS", "QUARTEIRIZADA", "GERAL"]
    posto_nome: str = Field(description="Nome padronizado do posto/condomínio.")
    funcionario_nome: str = Field(description="Nome do funcionário titular.")
    cobertura_nome: str = Field(description="Nome de quem vai cobrir (se mencionado).")
    empresa_terceira: str = Field(description="Nome da empresa quarteirizada (se aplicável).")
    titulo: str = Field(description="Título objetivo do evento.")
    detalhes: str = Field(description="Detalhes: tamanhos de uniforme/calçado do cadastro, litros/itens, horários.")
    data_inicio: str = Field(description="YYYY-MM-DD")
    data_fim: str = Field(description="YYYY-MM-DD ou vazio")

class CadastroRapido(BaseModel):
    tipo: Literal["POSTO", "FUNCIONARIO"]
    nome: str
    posto_nome: str = ""
    tam_uniforme: str = ""
    tam_calcado: str = ""
    endereco: str = ""

class AcaoIA(BaseModel):
    intencao: Literal["AGENDAR", "CONCLUIR", "CONSULTAR", "CADASTRAR"] = Field(
        description="AGENDAR para criar eventos; CONCLUIR para dar baixa em tarefas citadas; CADASTRAR para registrar postos/funcionários; CONSULTAR para responder perguntas sobre a agenda."
    )
    novos_eventos: List[NovoEvento] = Field(default_factory=list)
    cadastros: List[CadastroRapido] = Field(default_factory=list)
    ids_para_concluir: List[int] = Field(default_factory=list, description="IDs dos eventos pendentes que o usuário pediu para concluir/dar baixa.")
    resposta_falada: str = Field(description="Resposta direta, curta e natural para o gestor ler/ouvir.")

REGRAS_ANTECEDENCIA = {
    "FERIAS": 20,
    "QUARTEIRIZADA": 5,
    "PRODUTOS": 3,
    "UNIFORME": 3,
    "COBERTURA": 2,
    "FOLGA": 1,
    "GERAL": 2,
}

def build_context_prompt():
    hoje = datetime.now()
    dias_semana = ["Segunda-feira", "Terça-feira", "Quarta-feira", "Quinta-feira", "Sexta-feira", "Sábado", "Domingo"]
    conn = get_db()
    postos = [dict(r) for r in conn.execute("SELECT nome, endereco FROM postos").fetchall()]
    funcs = [dict(r) for r in conn.execute("SELECT nome, posto_nome, tam_uniforme, tam_calcado FROM funcionarios").fetchall()]
    pendentes = [dict(r) for r in conn.execute(
        "SELECT id, categoria, posto_nome, funcionario_nome, cobertura_nome, empresa_terceira, titulo, detalhes, data_inicio, data_fim FROM eventos WHERE status = 'PENDENTE' ORDER BY data_inicio ASC LIMIT 60"
    ).fetchall()]
    conn.close()

    return f"""
Você é o copiloto operacional ultra-rápido da empresa '{EMPRESA_NOME}' (limpeza predial e terceirização).
Data atual: {hoje.strftime('%Y-%m-%d')} ({dias_semana[hoje.weekday()]}).

BASE CONHECIDA DA EMPRESA (Use isso para preencher automaticamente postos, tamanhos de uniforme/calçado e evitar digitação):
- Postos cadastrados: {json.dumps(postos, ensure_ascii=False)}
- Funcionários cadastrados: {json.dumps(funcs, ensure_ascii=False)}
- Eventos pendentes atuais (com ID): {json.dumps(pendentes, ensure_ascii=False)}

REGRAS DE AGILIDADE:
1. Se o gestor citar um funcionário cadastrado sem dizer o posto, preencha 'posto_nome' automaticamente com o posto dele.
2. Se o gestor pedir uniforme/calçado para um funcionário cadastrado sem falar o tamanho, preencha os tamanhos do cadastro nos 'detalhes'.
3. Se o gestor falar várias demandas na mesma frase, crie todos os itens em 'novos_eventos'.
4. Se o gestor disser que algo já foi entregue/feito/concluído, identifique o ID correspondente na lista de pendentes e coloque em 'ids_para_concluir'.
5. Se o gestor fizer uma pergunta ("quem está de férias?", "o que falta cobrir?", "o que tem pra sexta?"), use intencao='CONSULTAR' e dê a resposta completa e resumida em 'resposta_falada'.
"""

def executar_acao_ia(acao: AcaoIA):
    conn = get_db()
    cur = conn.cursor()

    if acao.cadastros:
        for c in acao.cadastros:
            if c.tipo == "POSTO":
                cur.execute(
                    "INSERT INTO postos (nome, endereco) VALUES (?, ?) ON CONFLICT(nome) DO UPDATE SET endereco=excluded.endereco",
                    (c.nome.strip(), c.endereco.strip())
                )
            elif c.tipo == "FUNCIONARIO":
                cur.execute("""
                    INSERT INTO funcionarios (nome, posto_nome, tam_uniforme, tam_calcado)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(nome) DO UPDATE SET
                        posto_nome=COALESCE(NULLIF(excluded.posto_nome, ''), funcionarios.posto_nome),
                        tam_uniforme=COALESCE(NULLIF(excluded.tam_uniforme, ''), funcionarios.tam_uniforme),
                        tam_calcado=COALESCE(NULLIF(excluded.tam_calcado, ''), funcionarios.tam_calcado)
                """, (c.nome.strip(), c.posto_nome.strip(), c.tam_uniforme.strip(), c.tam_calcado.strip()))
                if c.posto_nome.strip():
                    cur.execute("INSERT OR IGNORE INTO postos (nome) VALUES (?)", (c.posto_nome.strip(),))

    if acao.novos_eventos:
        for ev in acao.novos_eventos:
            dias_alerta = REGRAS_ANTECEDENCIA.get(ev.categoria, 2)
            cur.execute("""
                INSERT INTO eventos (
                    categoria, posto_nome, funcionario_nome, cobertura_nome,
                    empresa_terceira, titulo, detalhes, data_inicio, data_fim, alerta_dias_antes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                ev.categoria, ev.posto_nome.strip(), ev.funcionario_nome.strip(),
                ev.cobertura_nome.strip(), ev.empresa_terceira.strip(),
                ev.titulo.strip(), ev.detalhes.strip(), ev.data_inicio.strip(),
                ev.data_fim.strip(), dias_alerta
            ))
            if ev.posto_nome.strip():
                cur.execute("INSERT OR IGNORE INTO postos (nome) VALUES (?)", (ev.posto_nome.strip(),))

    if acao.ids_para_concluir:
        for ev_id in acao.ids_para_concluir:
            cur.execute("UPDATE eventos SET status = 'CONCLUIDO' WHERE id = ?", (ev_id,))

    conn.commit()
    conn.close()

# ==========================================
# WHATSAPP (CALLMEBOT) & SCHEDULER
# ==========================================
def enviar_whatsapp(mensagem: str) -> bool:
    if not WHATSAPP_PHONE or not CALLMEBOT_APIKEY:
        print(f"[WHATSAPP SIMULADO]: {mensagem}")
        return False
    try:
        texto_codificado = urllib.parse.quote(mensagem)
        url = f"https://api.callmebot.com/whatsapp.php?phone={WHATSAPP_PHONE}&text={texto_codificado}&apikey={CALLMEBOT_APIKEY}"
        r = requests.get(url, timeout=15)
        return r.status_code == 200
    except Exception as e:
        print(f"Erro ao enviar WhatsApp: {e}")
        return False

def verificar_alertas_diarios():
    conn = get_db()
    cur = conn.cursor()
    hoje = date.today()
    hoje_str = hoje.isoformat()

    eventos = cur.execute("SELECT * FROM eventos WHERE status = 'PENDENTE' ORDER BY data_inicio ASC").fetchall()
    mensagens = []

    for ev in eventos:
        try:
            dt_inicio = date.fromisoformat(ev["data_inicio"])
        except ValueError:
            continue

        dias_faltando = (dt_inicio - hoje).days
        alerta_antecedencia = ev["alerta_dias_antes"] or 2

        if dias_faltando <= alerta_antecedencia and ev["ultimo_alerta_enviado"] != hoje_str:
            quando = "HOJE" if dias_faltando == 0 else (f"EM {dias_faltando} DIA(S)" if dias_faltando > 0 else f"ATRASADO ({abs(dias_faltando)}d)")
            linha = f"• *[{ev['categoria']}] {quando} ({ev['data_inicio']})*\n  {ev['titulo']}"
            if ev["posto_nome"]:
                linha += f"\n  🏢 Posto: {ev['posto_nome']}"
            if ev["funcionario_nome"]:
                linha += f"\n  👤 Func.: {ev['funcionario_nome']}"
            if ev["categoria"] in ("FERIAS", "FOLGA"):
                cob = ev["cobertura_nome"] if ev["cobertura_nome"] else "⚠️ SEM COBERTURA DEFINIDA!"
                linha += f"\n  🔄 Cobertura: {cob}"
            if ev["empresa_terceira"]:
                linha += f"\n  🤝 Quarteirizada: {ev['empresa_terceira']}"
            if ev["detalhes"]:
                linha += f"\n  📝 Obs: {ev['detalhes']}"

            mensagens.append(linha)
            cur.execute("UPDATE eventos SET ultimo_alerta_enviado = ? WHERE id = ?", (hoje_str, ev["id"]))

    conn.commit()
    conn.close()

    if mensagens:
        texto_final = f"📋 *AGENDA {EMPRESA_NOME.upper()}*\nResumo operacional ({hoje.strftime('%d/%m/%Y')}):\n\n" + "\n\n".join(mensagens)
        enviar_whatsapp(texto_final)

scheduler = BackgroundScheduler()
try:
    h, m = map(int, HORA_ALERTA.split(":"))
    scheduler.add_job(verificar_alertas_diarios, "cron", hour=h, minute=m)
    scheduler.start()
except Exception as e:
    print(f"Erro ao iniciar agendador: {e}")

# ==========================================
# AUTENTICAÇÃO
# ==========================================
def verificar_auth(request: Request):
    if not request.session.get("autenticado"):
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    return True

@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, erro: str = ""):
    return HTMLResponse(f"""
    <!DOCTYPE html>
    <html lang="pt-BR">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Login - {EMPRESA_NOME}</title>
        <script src="https://cdn.tailwindcss.com"></script>
    </head>
    <body class="bg-slate-950 text-white flex items-center justify-center min-h-screen p-4">
        <form method="post" action="/login" class="bg-slate-900 p-6 rounded-2xl shadow-xl w-full max-w-sm border border-slate-800">
            <h1 class="text-xl font-bold text-emerald-400 mb-1">{EMPRESA_NOME}</h1>
            <p class="text-slate-400 text-sm mb-6">Acesso rápido operacional</p>
            {"<p class='bg-red-500/20 text-red-300 text-sm p-2 rounded mb-4'>Senha incorreta.</p>" if erro else ""}
            <input type="password" name="password" placeholder="Digite sua senha" required autofocus
                class="w-full px-4 py-3 rounded-xl bg-slate-950 border border-slate-700 text-white focus:outline-none focus:border-emerald-500 mb-4">
            <button type="submit" class="w-full bg-emerald-600 hover:bg-emerald-500 font-semibold py-3 rounded-xl transition">
                Entrar
            </button>
        </form>
    </body>
    </html>
    """)

@app.post("/login")
def login_action(request: Request, password: str = Form(...)):
    if password == ADMIN_PASSWORD:
        request.session["autenticado"] = True
        return RedirectResponse("/", status_code=303)
    return RedirectResponse("/login?erro=1", status_code=303)

@app.get("/logout")
def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)

# ==========================================
# ROTAS PRINCIPAIS
# ==========================================
@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, filtro: str = "TODOS", busca: str = "", auth: bool = Depends(verificar_auth)):
    conn = get_db()
    query = "SELECT * FROM eventos WHERE 1=1"
    params = []

    if filtro == "CONCLUIDOS":
        query += " AND status = 'CONCLUIDO'"
    elif filtro == "SEM_COBERTURA":
        query += " AND status = 'PENDENTE' AND categoria IN ('FERIAS', 'FOLGA') AND (cobertura_nome IS NULL OR cobertura_nome = '')"
    else:
        query += " AND status = 'PENDENTE'"
        if filtro != "TODOS":
            query += " AND categoria = ?"
            params.append(filtro)

    if busca:
        query += " AND (titulo LIKE ? OR posto_nome LIKE ? OR funcionario_nome LIKE ? OR cobertura_nome LIKE ? OR detalhes LIKE ? OR empresa_terceira LIKE ?)"
        termo = f"%{busca}%"
        params.extend([termo] * 6)

    query += " ORDER BY data_inicio ASC, id DESC"
    eventos = conn.execute(query, params).fetchall()
    postos = conn.execute("SELECT * FROM postos ORDER BY nome ASC").fetchall()
    funcionarios = conn.execute("SELECT * FROM funcionarios ORDER BY nome ASC").fetchall()
    sem_cobertura_count = conn.execute(
        "SELECT COUNT(*) FROM eventos WHERE status = 'PENDENTE' AND categoria IN ('FERIAS', 'FOLGA') AND (cobertura_nome IS NULL OR cobertura_nome = '')"
    ).fetchone()[0]
    conn.close()

    return templates.TemplateResponse("index.html", {
        "request": request,
        "empresa_nome": EMPRESA_NOME,
        "eventos": eventos,
        "postos": postos,
        "funcionarios": funcionarios,
        "filtro": filtro,
        "busca": busca,
        "sem_cobertura_count": sem_cobertura_count,
        "hoje": date.today().isoformat()
    })

@app.post("/api/comando-texto")
async def comando_texto(request: Request, auth: bool = Depends(verificar_auth)):
    if not ai_client:
        return JSONResponse({"ok": False, "erro": "Chave GEMINI_API_KEY não configurada."}, status_code=400)
    data = await request.json()
    texto = data.get("texto", "").strip()
    if not texto:
        return JSONResponse({"ok": False, "erro": "Comando vazio."}, status_code=400)

    try:
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=texto,
            config=types.GenerateContentConfig(
                system_instruction=build_context_prompt(),
                response_mime_type="application/json",
                response_schema=AcaoIA,
                temperature=0.1,
            ),
        )
        acao = AcaoIA.model_validate_json(response.text)
        executar_acao_ia(acao)
        return {
            "ok": True,
            "intencao": acao.intencao,
            "mensagem": acao.resposta_falada,
            "recarregar": acao.intencao != "CONSULTAR"
        }
    except Exception as e:
        return JSONResponse({"ok": False, "erro": str(e)}, status_code=500)

@app.post("/api/comando-audio")
async def comando_audio(request: Request, audio: UploadFile = File(...), auth: bool = Depends(verificar_auth)):
    if not ai_client:
        return JSONResponse({"ok": False, "erro": "Chave GEMINI_API_KEY não configurada."}, status_code=400)
    try:
        audio_bytes = await audio.read()
        mime_type = audio.content_type or "audio/webm"
        response = ai_client.models.generate_content(
            model="gemini-2.5-flash",
            contents=[
                types.Part.from_bytes(data=audio_bytes, mime_type=mime_type),
                "Processe este comando de voz do gestor."
            ],
            config=types.GenerateContentConfig(
                system_instruction=build_context_prompt(),
                response_mime_type="application/json",
                response_schema=AcaoIA,
                temperature=0.1,
            ),
        )
        acao = AcaoIA.model_validate_json(response.text)
        executar_acao_ia(acao)
        return {
            "ok": True,
            "intencao": acao.intencao,
            "mensagem": acao.resposta_falada,
            "recarregar": acao.intencao != "CONSULTAR"
        }
    except Exception as e:
        return JSONResponse({"ok": False, "erro": str(e)}, status_code=500)

@app.post("/evento/{evento_id}/definir-cobertura")
def definir_cobertura(evento_id: int, cobertura_nome: str = Form(...), auth: bool = Depends(verificar_auth)):
    conn = get_db()
    conn.execute("UPDATE eventos SET cobertura_nome = ? WHERE id = ?", (cobertura_nome.strip(), evento_id))
    conn.commit()
    conn.close()
    return RedirectResponse("/", status_code=303)

@app.post("/evento/{evento_id}/concluir")
def concluir_evento(evento_id: int, auth: bool = Depends(verificar_auth)):
    conn = get_db()
    conn.execute("UPDATE eventos SET status = 'CONCLUIDO' WHERE id = ?", (evento_id,))
    conn.commit()
    conn.close()
    return RedirectResponse("/", status_code=303)

@app.post("/evento/{evento_id}/excluir")
def excluir_evento(evento_id: int, auth: bool = Depends(verificar_auth)):
    conn = get_db()
    conn.execute("DELETE FROM eventos WHERE id = ?", (evento_id,))
    conn.commit()
    conn.close()
    return RedirectResponse("/", status_code=303)

@app.post("/evento/novo")
def criar_evento_manual(
    categoria: str = Form(...),
    titulo: str = Form(...),
    posto_nome: str = Form(""),
    funcionario_nome: str = Form(""),
    cobertura_nome: str = Form(""),
    empresa_terceira: str = Form(""),
    data_inicio: str = Form(...),
    data_fim: str = Form(""),
    detalhes: str = Form(""),
    auth: bool = Depends(verificar_auth)
):
    dias_alerta = REGRAS_ANTECEDENCIA.get(categoria, 2)
    conn = get_db()
    conn.execute("""
        INSERT INTO eventos (
            categoria, posto_nome, funcionario_nome, cobertura_nome,
            empresa_terceira, titulo, detalhes, data_inicio, data_fim, alerta_dias_antes
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (categoria, posto_nome.strip(), funcionario_nome.strip(), cobertura_nome.strip(), empresa_terceira.strip(), titulo.strip(), detalhes.strip(), data_inicio, data_fim, dias_alerta))
    if posto_nome.strip():
        conn.execute("INSERT OR IGNORE INTO postos (nome) VALUES (?)", (posto_nome.strip(),))
    conn.commit()
    conn.close()
    return RedirectResponse("/", status_code=303)

@app.post("/funcionario/novo")
def novo_funcionario(
    nome: str = Form(...),
    posto_nome: str = Form(""),
    tam_uniforme: str = Form(""),
    tam_calcado: str = Form(""),
    auth: bool = Depends(verificar_auth)
):
    conn = get_db()
    conn.execute("""
        INSERT INTO funcionarios (nome, posto_nome, tam_uniforme, tam_calcado)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(nome) DO UPDATE SET
            posto_nome=excluded.posto_nome,
            tam_uniforme=excluded.tam_uniforme,
            tam_calcado=excluded.tam_calcado
    """, (nome.strip(), posto_nome.strip(), tam_uniforme.strip(), tam_calcado.strip()))
    if posto_nome.strip():
        conn.execute("INSERT OR IGNORE INTO postos (nome) VALUES (?)", (posto_nome.strip(),))
    conn.commit()
    conn.close()
    return RedirectResponse("/", status_code=303)

@app.post("/api/forcar-alertas")
def forcar_alertas(auth: bool = Depends(verificar_auth)):
    conn = get_db()
    conn.execute("UPDATE eventos SET ultimo_alerta_enviado = '' WHERE status = 'PENDENTE'")
    conn.commit()
    conn.close()
    verificar_alertas_diarios()
    return {"ok": True, "mensagem": "Resumo enviado para seu WhatsApp!"}