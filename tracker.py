import datetime
import json
import os
import sys
from zoneinfo import ZoneInfo

import gspread
import requests

INSTAGRAM_ACCOUNT = "festivalarronches"
SHEET_NAME = "Instagram_Festival_Tracker"


def get_env(name):
    """Lê um secret e falha com uma mensagem clara se estiver vazio."""
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(
            f"{name} está vazio. Confirma o secret no GitHub e o bloco 'env:' do workflow."
        )
    return value


def get_instagram_followers():
    """Obtém os seguidores através da API oficial do Instagram."""
    # Modo de teste: permite validar o Google Sheet antes de teres o token
    fake = os.getenv("FAKE_FOLLOWERS")
    if fake:
        print("Aviso: a usar FAKE_FOLLOWERS (modo de teste).")
        return int(fake)

    token = get_env("INSTA_TOKEN")
    try:
        response = requests.get(
            "https://graph.instagram.com/v23.0/me",
            params={"fields": "username,followers_count", "access_token": token},
            timeout=30,
        )
    except requests.RequestException as e:
        # Não mostra o erro original: o URL dele inclui o token
        raise RuntimeError(f"Falha de rede ao contactar o Instagram ({type(e).__name__}).") from None

    if response.status_code != 200:
        raise RuntimeError(
            f"Erro na API do Instagram (Status {response.status_code}): {response.text[:500]}"
        )

    data = response.json()
    # A API pode devolver os campos diretamente ou dentro de "data": [...]
    if isinstance(data.get("data"), list) and data["data"]:
        data = data["data"][0]

    # Confirma que o token pertence mesmo à conta esperada
    if data.get("username", "").lower() != INSTAGRAM_ACCOUNT.lower():
        raise RuntimeError(
            f"O token pertence a '{data.get('username')}', não a '{INSTAGRAM_ACCOUNT}'."
        )
    if "followers_count" not in data:
        raise RuntimeError("A API não devolveu followers_count. A conta é profissional?")

    return data["followers_count"]


def open_sheet():
    try:
        creds = json.loads(get_env("GOOGLE_CREDS"))
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"GOOGLE_CREDS não é JSON válido ({e.msg}). Cola o ficheiro .json completo no secret."
        ) from None

    client = gspread.service_account_from_dict(creds)
    sheet_id = os.getenv("SHEET_ID", "").strip()
    try:
        # Com SHEET_ID não é preciso ter a Google Drive API ativa
        book = client.open_by_key(sheet_id) if sheet_id else client.open(SHEET_NAME)
    except (gspread.exceptions.SpreadsheetNotFound, PermissionError) as e:
        raise RuntimeError(
            f"Folha não encontrada ou sem acesso. Partilha-a como Editor com {creds.get('client_email')}"
            f" e confirma que a Google Sheets API está ativa. Detalhe: {e.__cause__ or e}"
        ) from None
    return book.sheet1


def find_row(values, day):
    """Procura o dia na coluna A, seja data verdadeira (número) ou texto."""
    serial = (day - datetime.date(1899, 12, 30)).days  # como o Sheets guarda datas
    texts = {day.strftime("%d/%m/%Y"), day.isoformat()}
    for row, value in enumerate(values, start=1):
        if isinstance(value, (int, float)):
            if int(value) == serial:
                return row
        elif str(value).strip() in texts:
            return row
    return None


def save_followers(day, followers):
    """Escreve os seguidores na linha do dia; se não existir, acrescenta uma linha."""
    sheet = open_sheet()
    print(f"A escrever em: {sheet.spreadsheet.title} / {sheet.title} / {sheet.url}")
    dates = sheet.col_values(1, value_render_option="UNFORMATTED_VALUE")
    row = find_row(dates, day)
    if row:
        sheet.update_cell(row, 2, followers)
        print(f"Atualizada a linha {row}.")
    else:
        # AAAA-MM-DD não troca o dia com o mês, seja qual for o idioma da folha
        sheet.append_row([day.isoformat(), followers], value_input_option="USER_ENTERED")
        print("Data não encontrada na folha; linha acrescentada no fim.")


if __name__ == "__main__":
    today = datetime.datetime.now(ZoneInfo("Europe/Lisbon")).date()

    try:
        followers_count = get_instagram_followers()
        save_followers(today, followers_count)
        print(f"[{today:%d/%m/%Y}] Sucesso: {followers_count} seguidores registados para '{INSTAGRAM_ACCOUNT}'.")
    except Exception as e:
        # O tipo do erro também conta: alguns erros têm mensagem vazia
        print(f"Erro ao executar o tracking: {type(e).__name__}: {e}")
        sys.exit(1)  # faz o workflow falhar (e avisar-te) em vez de parecer sucesso