import io
import re
import csv
import datetime
from typing import Tuple, List, Optional, Dict
from fastapi import HTTPException
from app.core.config import settings
from app.parsers.base import BaseBankParser
from app.schemas.canonical import CanonicalTransaction, AccountSummary

class StructuredCsvParser(BaseBankParser):
    """
    Robust CSV parser with encoding auto-detection,
    exact integer cents parsing, and currency recognition.
    """

    def can_parse(self, content: bytes, filename: str) -> Tuple[bool, float]:
        if not filename.lower().endswith(('.csv', '.txt')):
            return False, 0.0

        # Check if text contains typical CSV headers
        text = self._decode_bytes(content[:2048])
        lower = text.lower()
        has_date = any(k in lower for k in ['datum', 'date', 'tag', 'zeitraum', 'buchung'])
        has_amount = any(k in lower for k in ['betrag', 'amount', 'umsatz', 'summe', 'wert'])

        if has_date and has_amount:
            return True, 0.85
        return True, 0.3  # Generic CSV fallback

    def parse_to_canonical(
        self,
        content: bytes,
        filename: str,
        tenant_id: str,
        client_entity_id: str = "default"
    ) -> Tuple[List[CanonicalTransaction], Optional[AccountSummary]]:
        text = self._decode_bytes(content)
        max_rows = settings.MAX_ROWS_PER_FILE
        rows = self._read_rows(text, max_rows)
        if not rows:
            return [], None
        columns = list(rows[0])

        def preferred(*names):
            return next((c for name in names for c in columns if c.casefold() == name), None)

        # A description headed "Buchungstext" or a value date must not win over the booking date.
        date_col = preferred('buchungstag', 'buchungsdatum', 'transaction booking date', 'booking date',
                             'datum', 'date', 'tag', 'buchung') or next(
            (c for c in columns if re.search(r'datum|date|buchungstag|zeitraum', c, re.I)
             and not re.search(r'valuta|wertstellung|invoice|value date', c, re.I)), None)
        valuta_col = next((c for c in columns if c != date_col and re.search(r'valuta|wertstellung|value date', c, re.I)), None)
        amount_col = preferred('betrag', 'amount', 'transaction amount', 'booking amount', 'umsatz', 'summe', 'wert') or next(
            (c for c in columns if re.search(r'betrag|amount|umsatz|summe', c, re.I)
             and not re.search(r'art|typ|foreign|fremd|invoice|gebühr|fee|saldo|balance', c, re.I)), None)
        curr_col = next((c for c in columns if any(k in str(c).lower() for k in ['währung', 'waehrung', 'currency', 'wkz', 'curr']) and not re.search(r'foreign|fremd|invoice', c, re.I)), None)
        fx_curr_col = preferred('transaction foreign currency', 'foreign currency', 'fremdwährung', 'fremdwaehrung')
        fx_amount_col = preferred('transaction foreign amount', 'foreign amount', 'fremdwährungsbetrag', 'fremdwaehrungsbetrag')
        booking_amount_col = preferred('booking amount')
        saldo_col = next((c for c in columns if any(k in str(c).lower() for k in ['saldo nach buchung', 'kontostand nach', 'endsaldo', 'saldo'])), None)
        iban_col = preferred('iban auftragskonto', 'auftragskonto iban', 'auftragskonto', 'iban', 'kontonummer')
        bank_col = next((c for c in columns if any(k in str(c).lower() for k in ['bankname', 'institut', 'bank'])), None)

        # Counterparty / Partner column
        partner_col = next((c for c in columns if c != iban_col and 'iban' not in str(c).lower() and any(k in str(c).lower() for k in ['beguenstigter', 'begünstigter', 'zahlungspflichtiger', 'empfänger', 'empfaenger', 'partner', 'karteninhaber', 'name zahlungsbeteiligter'])), None)
        partner_iban_col = next((c for c in columns if c != iban_col and any(k in str(c).lower() for k in ['partner iban', 'kontonummer/iban', 'gegenkonto iban', 'iban zahlungsbeteiligter'])), None)

        # Purpose / Verwendungszweck column
        purpose_col = next((c for c in columns if any(k in str(c).lower() for k in ['verwendungszweck', 'zahlungsgrund', 'zweck', 'purpose'])), None)

        # General text / description column
        text_col = next((c for c in columns if c not in (iban_col, partner_col, purpose_col) and any(k in str(c).lower() for k in ['beschreibung', 'description', 'text', 'details', 'name', 'buchungstext'])), None)

        # Dedicated reference column (must not be the bank account itself)
        ref_col = next((c for c in columns if c not in (iban_col, partner_col, purpose_col, text_col) and any(k in str(c).lower() for k in ['referenz', 'reference', 'transaction id', 'beleg', 'transaktion', 'auftragsnummer', 'mandatsreferenz'])), None)

        if not date_col or not amount_col:
            return [], None

        account_id = "Bank_CSV"
        bank_name = "Structured CSV"
        if iban_col:
            owners = [re.sub(r"\s+", "", row[iban_col]).upper() for row in rows]
            if any(owners) and not all(owners):
                raise HTTPException(422, "Auftragskonto fehlt in einem Teil der CSV-Buchungen.")
            account_id = owners[0] or account_id
        if bank_col and rows[0][bank_col]:
            bank_name = str(rows[0][bank_col]).strip()

        transactions: List[CanonicalTransaction] = []
        row_saldos: List[Tuple[int, int]] = []

        for idx, row in enumerate(rows):
            date_val = str(row[date_col]).strip() if row[date_col] else ""
            parsed_date = self._parse_date(date_val)

            raw_amount = str(row[amount_col]).strip() if row[amount_col] else ""
            if not raw_amount:
                amount_cents, detected_curr, is_valid_amount = 0, None, False
            else:
                amount_cents, detected_curr, is_valid_amount = self._parse_amount_to_cents(raw_amount)

            row_validation = "VALID"
            row_warnings = []

            if not parsed_date:
                row_validation = "ERROR"
                row_warnings.append(f"Invalid calendar date: '{date_val}'")

            if not is_valid_amount:
                row_validation = "ERROR"
                row_warnings.append(f"Unparseable numeric amount: '{raw_amount}'")

            # Per-row account ID isolation (prevents account mixing across multiple rows/IBANs)
            row_account_id = account_id
            if iban_col and row[iban_col]:
                row_account_id = owners[idx]

            curr = row[curr_col].strip().upper() if curr_col and row[curr_col] else (detected_curr or "EUR")
            if not re.fullmatch(r"[A-Z]{3}", curr) or (detected_curr and detected_curr != curr):
                row_validation = "ERROR"
                row_warnings.append("Unklare oder widersprüchliche Währung.")

            fx_currency = row[fx_curr_col].upper() if fx_curr_col else ""
            fx_value = row[fx_amount_col] if fx_amount_col else ""
            fx_cents = None
            if fx_currency or fx_value:
                fx_cents, detected_fx, valid_fx = self._parse_amount_to_cents(fx_value)
                if (not valid_fx or not re.fullmatch(r"[A-Z]{3}", fx_currency)
                        or (detected_fx and detected_fx != fx_currency)):
                    row_validation = "ERROR"
                    row_warnings.append("Unklare Fremdwährung oder ungültiger Fremdwährungsbetrag.")
            if booking_amount_col and row[booking_amount_col]:
                settled, detected_settled, valid_settled = self._parse_amount_to_cents(row[booking_amount_col])
                if not valid_settled or settled != amount_cents or (detected_settled and detected_settled != curr):
                    row_validation = "ERROR"
                    row_warnings.append("Buchungsbetrag stimmt nicht mit dem Transaktionsbetrag überein.")

            # Construct clear, professional booking description
            text_parts = []
            if partner_col and row[partner_col]:
                p_val = str(row[partner_col]).strip()
                if p_val:
                    text_parts.append(p_val)
            if purpose_col and row[purpose_col]:
                purp_val = str(row[purpose_col]).strip()
                if purp_val and purp_val not in text_parts:
                    text_parts.append(purp_val)
            elif text_col and row[text_col]:
                t_val = str(row[text_col]).strip()
                if t_val and t_val not in text_parts:
                    text_parts.append(t_val)

            if text_parts:
                desc = " - ".join(text_parts)
            elif text_col and row[text_col]:
                desc = str(row[text_col]).strip()
            elif purpose_col and row[purpose_col]:
                desc = str(row[purpose_col]).strip()
            else:
                desc = ""

            # Reference extraction: dedicated column or regex invoice pattern
            ref = ""
            if ref_col and row[ref_col]:
                ref = str(row[ref_col]).strip()

            if not ref and purpose_col and row[purpose_col]:
                p_str = str(row[purpose_col]).strip()
                match = re.search(r'\b(?:RE-|RE\s+|Rechnung\s*(?:Nr\.?)?\s*|Rg\.?\s*|INV-|Invoice\s*(?:No\.?)?\s*)([A-Za-z0-9\-_/]+)\b', p_str, re.IGNORECASE)
                if match:
                    ref = match.group(0).strip()

            if not ref:
                ref = f"CSV-{idx+1}"

            if saldo_col and row[saldo_col]:
                raw_saldo = str(row[saldo_col]).strip()
                saldo_cents, saldo_currency, valid_saldo = self._parse_amount_to_cents(raw_saldo)
                if valid_saldo and (not saldo_currency or saldo_currency == curr):
                    row_saldos.append((amount_cents, saldo_cents))
                else:
                    row_validation = "ERROR"
                    row_warnings.append("Ungültiger Kontostand.")

            parsed_valuta = (
                self._parse_date(str(row[valuta_col]).strip())
                if (valuta_col and row[valuta_col])
                else None
            )
            if valuta_col and row[valuta_col] and parsed_valuta is None:
                row_validation = "ERROR"
                row_warnings.append("Ungültiges Valutadatum.")
            partner_val = (
                str(row[partner_col]).strip()
                if (partner_col and row[partner_col] and str(row[partner_col]).strip())
                else None
            )
            partner_iban_val = (
                re.sub(r"\s+", "", row[partner_iban_col]).upper()
                if (partner_iban_col and row[partner_iban_col] and str(row[partner_iban_col]).strip())
                else None
            )
            if partner_iban_val and row_account_id and partner_iban_val == row_account_id:
                partner_iban_val = None

            tx = CanonicalTransaction(
                tenant_id=tenant_id,
                client_entity_id=client_entity_id,
                account_id=row_account_id,
                bank_name=bank_name,
                source_file_id=filename,
                source_row_page=f"row_{idx+1}",
                booking_date=parsed_date,
                value_date=parsed_valuta,
                amount_cents=amount_cents,
                currency=curr,
                description=desc,
                partner=partner_val,
                partner_iban=partner_iban_val,
                foreign_currency=fx_currency or None,
                foreign_amount_cents=fx_cents,
                reference=ref,
                validation_status=row_validation,
                warnings=row_warnings
            )
            transactions.append(tx)

        opening_balance_cents = None
        closing_balance_cents = None
        if row_saldos and len(row_saldos) == len(transactions):
            # Accept both statement orders, but never let cancelling intermediate errors pass.
            forward = all(prev[1] + cur[0] == cur[1] for prev, cur in zip(row_saldos, row_saldos[1:]))
            reverse = all(cur[1] + prev[0] == prev[1] for prev, cur in zip(row_saldos, row_saldos[1:]))
            if reverse and not forward:
                row_saldos.reverse()
            elif not forward:
                for tx in transactions:
                    tx.validation_status = "ERROR"
                    tx.warnings.append("Laufende Kontostände stimmen nicht mit den Buchungen überein.")
            first_amount, first_saldo = row_saldos[0]
            _, last_saldo = row_saldos[-1]
            opening_balance_cents = first_saldo - first_amount
            closing_balance_cents = last_saldo

        account_summary = AccountSummary(
            account_id=account_id,
            bank_name=bank_name,
            client_entity_id=client_entity_id,
            transaction_count=len(transactions),
            files=[filename],
            opening_balance_cents=opening_balance_cents,
            closing_balance_cents=closing_balance_cents
        )

        return transactions, account_summary

    def _read_rows(self, text: str, max_rows: int) -> List[Dict[str, str]]:
        # csv.reader preserves literal "NA", leading zeros and quoted multiline fields.
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=self._detect_separator(text.lstrip()),
                            skipinitialspace=True, strict=True)
        headers = None
        rows = []
        try:
            for values in reader:
                if not values or (len(values) == 1 and not values[0].strip()):
                    continue
                if headers is None:
                    headers = [field.strip() or f"__blank_{i}" for i, field in enumerate(values)]
                    if len(headers) > 256 or len({h.casefold() for h in headers}) != len(headers):
                        raise HTTPException(422, "CSV enthält zu viele oder doppelte Spaltenüberschriften.")
                    continue
                if len(rows) >= max_rows:
                    raise HTTPException(413, f"CSV überschreitet das Limit von {max_rows} Buchungen.")
                if len(values) != len(headers):
                    raise HTTPException(422, f"CSV-Zeile {reader.line_num} hat eine abweichende Spaltenzahl.")
                rows.append(dict(zip(headers, (v.strip() for v in values))))
        except csv.Error as exc:
            raise HTTPException(422, f"CSV-Format in Zeile {reader.line_num} fehlerhaft.") from exc
        return rows

    def _decode_bytes(self, content: bytes) -> str:
        for enc in ['utf-8-sig', 'utf-8', 'windows-1252', 'latin-1']:
            try:
                return content.decode(enc)
            except UnicodeDecodeError:
                continue
        return content.decode('utf-8', errors='ignore')

    def _detect_separator(self, text: str) -> str:
        first_line = text.splitlines()[0] if text.splitlines() else ""
        counts = {";": first_line.count(";"), ",": first_line.count(","), "\t": first_line.count("\t")}
        return max(counts, key=counts.get) if any(counts.values()) else ";"

    def _parse_date(self, val: str) -> Optional[datetime.date]:
        # Recognize genuine timestamps, never silently clip a corrupt date or a second date.
        val = re.sub(r'[T ](?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:[.,]\d{1,6})?)?(?:Z|[+-](?:[01]\d|2[0-3]):?[0-5]\d)?$', '', val.strip())
        for fmt in ('%d.%m.%Y', '%Y-%m-%d', '%d/%m/%Y', '%Y/%m/%d', '%Y.%m.%d', '%d.%m.%y', '%d/%m/%y'):
            try:
                return datetime.datetime.strptime(val, fmt).date()
            except ValueError:
                continue
        return None

    def _parse_amount_to_cents(self, val: str) -> Tuple[int, Optional[str], bool]:
        """
        Extracts currency and converts amount string to exact integer cents without float.
        Returns (cents, currency, is_valid).
        """
        raw = val.upper().strip()
        aliases = {"€": "EUR", "$": "USD", "£": "GBP"}
        markers = re.findall(r"EUR|USD|GBP|CHF|[€$£]", raw)
        currency = aliases.get(markers[0], markers[0]) if markers else None
        invalid = (0, currency, False)
        if len(markers) > 1 or len(raw) > 64:
            return invalid
        # Reject stray characters, conflicting signs, partial decimals and ambiguous thousands.
        raw = re.sub(r"^(?:EUR|USD|GBP|CHF|[€$£])|(?:EUR|USD|GBP|CHF|[€$£])$", "", raw).strip()
        m = re.fullmatch(r"([+-]?)\s*([0-9][0-9., '\u00a0\u202f]*)\s*(SOLL|HABEN|CR|DR|S|H|[+-])?", raw)
        if not m:
            return invalid
        prefix, number, suffix = m.groups()
        if prefix and suffix:
            return invalid
        number = number.strip()
        if re.fullmatch(r"[0-9]{1,3}(?:[ '\u00a0\u202f][0-9]{3})+(?:[.,][0-9]{1,2})?", number):
            number = re.sub(r"[ '\u00a0\u202f]", "", number)
        elif re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]{3})+,[0-9]{1,2}", number):
            number = number.replace(".", "")
        elif re.fullmatch(r"[0-9]{1,3}(?:,[0-9]{3})+\.[0-9]{1,2}", number):
            number = number.replace(",", "")
        if not re.fullmatch(r"[0-9]{1,13}(?:[.,][0-9]{1,2})?", number):
            return invalid
        whole, _, part = number.replace(",", ".").partition(".")
        cents = int(whole) * 100 + int(part.ljust(2, "0"))
        sign = -1 if (prefix or suffix) in ("-", "SOLL", "S", "DR") else 1
        return sign * cents, currency, True
