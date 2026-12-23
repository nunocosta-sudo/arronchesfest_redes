import datetime
import json
import os
import sys
from zoneinfo import ZoneInfo

import gspread
import requests

INSTAGRAM_ACCOUNT = "festivalarronches"
SHEET_NAME = "Instagram_Festival_Tracker"
API_URL = "https://graph.instagram.com/v23.0"
LISBON = ZoneInfo("Europe/Lisbon")

BACKFILL_DAYS = 90
MAX_EMPTY_DAYS = 3  # dias seguidos sem dados que ainda contam como "sem alterações"
DONE_CELL = "B1"  # a nota nesta célula indica que o histórico já foi preenchido


def get_env(name):
    """Lê um secret e falha com uma mensagem clara se estiver vazio."""
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(
            f"{name} está vazio. Confirma o secret no GitHub e o bloco 'env:' do workflow."
        )
    return value


def call_instagram(path, **params):
    """Faz um pedido à API do Instagram e devolve o JSON."""
    params["access_token"] = get_env("INSTA_TOKEN")
    try:
        response = requests.get(f"{API_URL}/{path}", params=params, timeout=30)
    except requests.RequestException as e:
        # Não mostra o erro original: o URL dele inclui o token
        raise RuntimeError(f"Falha de rede ao contactar o Instagram ({type(e).__name__}).") from None

    if response.status_code != 200:
        raise RuntimeError(
            f"Erro na API do Instagram (Status {response.status_code}): {response.text[:500]}"
        )
    return response.json()


def get_account():
    """Devolve (id da conta, número de seguidores)."""
    data = call_instagram("me", fields="user_id,username,followers_count")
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

    return data.get("user_id") or data.get("id"), data["followers_count"]


def get_daily_change(user_id, day):
    """Devolve (entradas, saídas) de seguidores nesse dia, ou None se não houver dados."""
    start = datetime.datetime.combine(day, datetime.time(), LISBON)
    end = datetime.datetime.combine(day + datetime.timedelta(days=1), datetime.time(), LISBON)
    data = call_instagram(
        f"{user_id}/insights",
        metric="follows_and_unfollows",
        period="day",
        metric_type="total_value",
        breakdown="follow_type",
        since=int(start.timestamp()),
        until=int(end.timestamp()) - 1,
    ).get("data")
    if not data:
        return None

    counts = {}
    for breakdown in data[0].get("total_value", {}).get("breakdowns", []):
        for result in breakdown.get("results", []):
            counts[result["dimension_values"][0]] = result["value"]
    # FOLLOWER = passou a seguir; NON_FOLLOWER = deixou de seguir
    return counts.get("FOLLOWER", 0), counts.get("NON_FOLLOWER", 0)


def estimate_history(user_id, today, followers):
    """Recua dia a dia a partir do total de hoje, descontando entradas e saídas."""
    history = {}
    total = followers
    gained = lost = empty = 0
    for offset in range(BACKFILL_DAYS):
        day = today - datetime.timedelta(days=offset)
        change = get_daily_change(user_id, day)
        if change is None:
            empty += 1
            if empty > MAX_EMPTY_DAYS:
                # Acabaram os dados: descarta os dias que só repetiam o valor
                for back in range(MAX_EMPTY_DAYS):
                    history.pop(day + datetime.timedelta(days=back), None)
                print(f"A API não tem dados anteriores a {day + datetime.timedelta(days=empty):%d/%m/%Y}.")
                break
            change = (0, 0)
        else:
            empty = 0
        gained += change[0]
        lost += change[1]
        total -= change[0] - change[1]
        if total < 0:
            raise RuntimeError("As contas do histórico deram um total negativo; nada foi escrito.")
        history[day - datetime.timedelta(days=1)] = total
    print(f"Histórico: {gained} entradas e {lost} saídas. Compara com as estatísticas da app.")
    return history


def write_history(sheet, history):
    """Preenche só células vazias e cria no topo as linhas de dias que faltem."""
    dates = sheet.col_values(1, value_render_option="UNFORMATTED_VALUE")
    values = sheet.col_values(2, value_render_option="UNFORMATTED_VALUE")

    updates, missing = [], []
    for day, total in sorted(history.items()):
        row = find_row(dates, day)
        if row is None:
            missing.append((day, total))
        elif row > len(values) or values[row - 1] == "":
            updates.append({"range": f"B{row}", "values": [[total]]})
    if updates:
        sheet.batch_update(updates)

    # Dias anteriores à primeira data da folha entram antes dela
    known = [(find_row(dates, day), day) for day in history if find_row(dates, day)]
    inserted = []
    if known:
        first_row, first_day = min(known)
        inserted = [[day.isoformat(), total] for day, total in missing if day < first_day]
        if inserted:
            sheet.insert_rows(inserted, row=first_row, value_input_option="USER_ENTERED")
    print(f"Histórico: {len(updates)} dias preenchidos e {len(inserted)} linhas novas no topo.")
    return len(updates) + len(inserted)


def backfill_once(sheet, user_id, today, followers):
    if sheet.get_note(DONE_CELL):
        return
    print(f"A preencher os últimos {BACKFILL_DAYS} dias (só acontece uma vez)...")
    if write_history(sheet, estimate_history(user_id, today, followers)):
        sheet.insert_note(
            DONE_CELL,
            f"Histórico estimado preenchido em {today:%d/%m/%Y}. Apaga esta nota para repetir.",
        )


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


def save_followers(sheet, day, followers):
    """Escreve os seguidores na linha do dia; se não existir, acrescenta uma linha."""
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


def main():
    today = datetime.datetime.now(LISBON).date()

    # Modo de teste: permite validar o Google Sheet antes de teres o token
    fake = os.getenv("FAKE_FOLLOWERS")
    if fake:
        print("Aviso: a usar FAKE_FOLLOWERS (modo de teste).")
        user_id, followers = None, int(fake)
    else:
        user_id, followers = get_account()

    sheet = open_sheet()
    save_followers(sheet, today, followers)
    print(f"[{today:%d/%m/%Y}] Sucesso: {followers} seguidores registados para '{INSTAGRAM_ACCOUNT}'.")

    if user_id:
        try:
            backfill_once(sheet, user_id, today, followers)
        except Exception as e:
            # O registo de hoje já está feito; o histórico volta a ser tentado amanhã
            print(f"::warning::Histórico não preenchido: {type(e).__name__}: {e}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        # O tipo do erro também conta: alguns erros têm mensagem vazia
        print(f"Erro ao executar o tracking: {type(e).__name__}: {e}")
        sys.exit(1)  # faz o workflow falhar (e avisar-te) em vez de parecer sucesso