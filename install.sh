#!/bin/bash
set -e

echo "====================================================="
echo "  INSTALADOR - AGENDA INTELIGENTE PREDIAL (2GB RAM)  "
echo "====================================================="
echo ""

echo "[1/5] Instalando pacotes leves do sistema..."
sudo apt-get update -y
sudo apt-get install -y python3 python3-venv python3-pip sqlite3 curl

echo ""
echo "[2/5] Configuração Inicial (Pressione ENTER para usar o padrão):"
read -p "Nome da Empresa [Gestão Predial]: " EMPRESA_NOME
EMPRESA_NOME=${EMPRESA_NOME:-"Gestão Predial"}

read -p "Seu Domínio (ex: agenda.seudominio.com.br): " DOMINIO
DOMINIO=${DOMINIO:-"localhost"}

read -p "Crie uma Senha de acesso ao painel [123456]: " ADMIN_PASSWORD
ADMIN_PASSWORD=${ADMIN_PASSWORD:-"123456"}

read -p "Cole sua Chave API do Google Gemini (AI Studio): " GEMINI_API_KEY

echo ""
echo "--- Configuração de Alertas WhatsApp (CallMeBot Gratuito) ---"
echo "Para ativar: salve +34 644 71 98 38 nos contatos e envie 'I allow callmebot to send me messages'"
read -p "Seu WhatsApp com DDI e DDD (ex: 5562999999999): " WHATSAPP_PHONE
read -p "Sua API Key recebida do CallMeBot: " CALLMEBOT_APIKEY
read -p "Horário diário dos avisos no WhatsApp [07:00]: " HORA_ALERTA
HORA_ALERTA=${HORA_ALERTA:-"07:00"}

SECRET_KEY=$(python3 -c "import secrets; print(secrets.token_hex(24))")

cat <<ENVEOF > .env
EMPRESA_NOME=$EMPRESA_NOME
DOMINIO=$DOMINIO
ADMIN_PASSWORD=$ADMIN_PASSWORD
SECRET_KEY=$SECRET_KEY
GEMINI_API_KEY=$GEMINI_API_KEY
WHATSAPP_PHONE=$WHATSAPP_PHONE
CALLMEBOT_APIKEY=$CALLMEBOT_APIKEY
HORA_ALERTA=$HORA_ALERTA
ENVEOF

echo ""
echo "[3/5] Criando ambiente virtual Python e instalando bibliotecas..."
python3 -m venv venv
./venv/bin/pip install --upgrade pip
./venv/bin/pip install -r requirements.txt

echo ""
echo "[4/5] Configurando notebook para funcionar com a tampa fechada..."
if [ -f /etc/systemd/logind.conf ]; then
    sudo sed -i 's/#HandleLidSwitch=suspend/HandleLidSwitch=ignore/g' /etc/systemd/logind.conf
    sudo sed -i 's/HandleLidSwitch=suspend/HandleLidSwitch=ignore/g' /etc/systemd/logind.conf
    sudo systemctl restart systemd-logind || true
fi

echo ""
echo "[5/5] Registrando serviço automático (systemd)..."
DIR_ATUAL=$(pwd)
USUARIO_ATUAL=$(whoami)

sudo bash -c "cat <<SVCEOF > /etc/systemd/system/agenda-predial.service
[Unit]
Description=Agenda Inteligente Predial ($EMPRESA_NOME)
After=network.target

[Service]
User=$USUARIO_ATUAL
WorkingDirectory=$DIR_ATUAL
ExecStart=$DIR_ATUAL/venv/bin/uvicorn app:app --host 0.0.0.0 --port 8000
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
SVCEOF"

sudo systemctl daemon-reload
sudo systemctl enable agenda-predial
sudo systemctl restart agenda-predial

echo ""
echo "====================================================="
echo "  INSTALAÇÃO CONCLUÍDA COM SUCESSO!                  "
echo "====================================================="
echo "Acesse localmente em: http://$(hostname -I | awk '{print $1}'):8000"
echo "Para publicar no domínio ($DOMINIO), aponte seu"
echo "Cloudflare Tunnel para: http://localhost:8000"
echo "====================================================="