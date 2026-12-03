import functools
import itertools
import json
import logging
import os
import threading
import time
from copy import deepcopy
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from db_config import DB_CONFIG
import attachment_service
import backup_service
from trip_flags import normalize_country_code

DATA_FILE = Path(__file__).with_name("viagem_data.json")
logger = logging.getLogger("controle_viagem.db")


def _env_float(name, default):
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return float(default)


# Cache em memória das viagens. Só é coerente com um único processo (render.yaml usa
# --workers 1); alterações feitas direto no banco (DBeaver) aparecem após este tempo.
CACHE_SECONDS = _env_float("TRIP_CACHE_SECONDS", 300)
# Uma conexão que ficou parada por mais que isso é testada (ping) antes de ser usada.
IDLE_PING_SECONDS = _env_float("DB_IDLE_PING_SECONDS", 90)
SLOW_DB_SECONDS = _env_float("DB_SLOW_LOG_SECONDS", 1.0)


def _log_if_slow(operation):
    """Registra no log (visível no Render) operações de banco mais lentas que o limite."""

    def decorator(function):
        @functools.wraps(function)
        def wrapper(self, *args, **kwargs):
            started = time.perf_counter()
            try:
                return function(self, *args, **kwargs)
            finally:
                elapsed = time.perf_counter() - started
                if elapsed >= SLOW_DB_SECONDS:
                    logger.warning("Operação lenta no banco: %s levou %.2fs", operation, elapsed)

        return wrapper

    return decorator


# (coleção dentro da viagem, tabela correspondente)
TRIP_COLLECTIONS = (
    ("pessoas", "participante"),
    ("gastos", "gasto"),
    ("atividades", "atividade"),
    ("reservas", "reserva"),
    ("planejamento", "planejamento_categoria"),
    ("anexos", "anexo"),
)


class StorageManager:
    @property
    def conn(self):
        return getattr(self._local, "conn", None)

    @conn.setter
    def conn(self, value):
        self._local.conn = value

    def __init__(self):
        self._local = threading.local()
        self.mysql_error = None
        self.backup_error = None
        self._backup_suspended = False
        self._cache_lock = threading.Lock()
        self._trip_cache = {}
        self._snapshots = {}
        self._revisions = itertools.count(1)
        self._summary_cache = None
        self._summary_cache_expires = 0
        self._multi_statements = False
        self.conn = None
        self.mysql_enabled = False

        try:
            if os.getenv("REQUIRE_MYSQL", "").strip().lower() in {"1", "true", "yes"}:
                required_settings = ("DB_HOST", "DB_USER", "DB_PASSWORD", "DB_NAME")
                missing = [name for name in required_settings if not os.getenv(name)]
                if missing:
                    raise RuntimeError(
                        "MySQL obrigatório, mas faltam configurações: " + ", ".join(missing)
                    )
            import mysql.connector

            self.conn = mysql.connector.connect(**DB_CONFIG)
            self.mysql_enabled = True
            self._create_tables()
            self._multi_statements = self._probe_multi_statements()
        except Exception as exc:  # pragma: no cover - depende do ambiente local
            self.mysql_error = exc
            self.mysql_enabled = False
            self.conn = None
            if os.getenv("REQUIRE_MYSQL", "").strip().lower() in {"1", "true", "yes"}:
                raise RuntimeError(
                    f"Não foi possível conectar ao MySQL obrigatório ({type(exc).__name__}: {str(exc)[:300]}) "
                    f"host={DB_CONFIG['host']} porta={DB_CONFIG['port']} usuario={DB_CONFIG['user']} "
                    f"banco={DB_CONFIG['database']} ssl={'sim' if not DB_CONFIG.get('ssl_disabled', True) else 'nao'}"
                ) from exc
        self._ensure_daily_backup()

    # ------------------------------------------------------------------ cache
    def _invalidate_cache(self, viagem_id=None, summary=True, forget=False):
        with self._cache_lock:
            if viagem_id is None:
                self._trip_cache.clear()
            else:
                self._trip_cache.pop(viagem_id, None)
            if forget:
                if viagem_id is None:
                    self._snapshots.clear()
                else:
                    self._snapshots.pop(viagem_id, None)
            if summary:
                self._summary_cache = None
                self._summary_cache_expires = 0

    def _remember_snapshot(self, viagem_id, trip):
        """Guarda a cópia exata entregue a quem leu a viagem (base do cálculo de diferenças)."""
        with self._cache_lock:
            snapshots = self._snapshots.setdefault(viagem_id, {})
            snapshots[trip["_rev"]] = deepcopy(trip)
            while len(snapshots) > 8:
                snapshots.pop(next(iter(snapshots)))

    def _get_cached_trip(self, viagem_id):
        if CACHE_SECONDS <= 0:
            return None
        now = time.monotonic()
        with self._cache_lock:
            entry = self._trip_cache.get(viagem_id)
            if entry and entry[0] > now:
                return deepcopy(entry[1])
        return None

    def _set_cached_trip(self, viagem_id, trip):
        if CACHE_SECONDS <= 0:
            return
        with self._cache_lock:
            self._trip_cache[viagem_id] = (time.monotonic() + CACHE_SECONDS, deepcopy(trip))

    # ------------------------------------------------------------- conexão
    def _connect(self):
        import mysql.connector

        self.conn = mysql.connector.connect(**DB_CONFIG)
        self.mysql_error = None
        self._local.last_used = time.monotonic()

    def _reset_connection(self):
        conn = self.conn
        self.conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def ensure_connection(self):
        """Garante uma conexão utilizável sem ir à rede em toda requisição.

        O teste de vida (ping) só acontece depois de um intervalo ocioso, que é quando o
        TiDB costuma derrubar conexões. Em uso contínuo nenhuma ida ao banco é gasta aqui.
        """
        if not self.mysql_enabled:
            return
        conn = self.conn
        now = time.monotonic()
        if conn is not None and now - getattr(self._local, "last_used", 0) < IDLE_PING_SECONDS:
            self._local.last_used = now
            return
        try:
            if conn is not None:
                conn.ping(reconnect=True, attempts=2, delay=1)
                self._local.last_used = now
                return
        except Exception:
            self._reset_connection()
        try:
            self._connect()
        except Exception as exc:  # pragma: no cover - depende da rede
            self.conn = None
            self.mysql_error = exc

    def _cursor(self, **kwargs):
        if self.conn is None:
            self.ensure_connection()
        if self.conn is None:
            raise RuntimeError("Não foi possível estabelecer conexão com o banco de dados.")
        self._local.last_used = time.monotonic()
        return self.conn.cursor(**kwargs)

    # --------------------------------------------------- execução em lote
    def request_stats(self):
        """(segundos no banco, idas ao banco) acumulados na requisição atual."""
        return getattr(self._local, "db_seconds", 0.0), getattr(self._local, "db_trips", 0)

    def reset_request_stats(self):
        self._local.db_seconds = 0.0
        self._local.db_trips = 0

    def _probe_multi_statements(self):
        cursor = None
        try:
            cursor = self.conn.cursor()
            results = 0
            for _ in cursor.execute("SELECT 1; SELECT 2", multi=True):
                if cursor.with_rows:
                    cursor.fetchall()
                    results += 1
            return results == 2
        except Exception:
            self._reset_connection()
            try:
                self._connect()
            except Exception:  # pragma: no cover - depende da rede
                pass
            return False
        finally:
            if cursor is not None:
                try:
                    cursor.close()
                except Exception:
                    pass

    def _execute_batch(self, statements, dictionary=False, transaction=False, retry=True):
        """Executa várias instruções SQL numa única ida ao banco.

        `statements` é uma lista de (sql, parâmetros). Retorna, para cada instrução,
        (linhas | None, linhas afetadas, último id gerado). Com `transaction=True` tudo
        é confirmado junto (ou desfeito se algo falhar), salvo se uma transação externa
        já estiver aberta (restauração de backup).
        """
        if not statements:
            return []
        use_transaction = transaction and not getattr(self._local, "external_transaction", False)
        started = time.perf_counter()
        cursor = self._cursor(dictionary=dictionary)
        try:
            if self._multi_statements:
                results = self._execute_multi(cursor, statements, use_transaction)
            else:
                results = self._execute_sequential(cursor, statements, use_transaction)
        except Exception as exc:
            if self._is_connection_error(exc):
                self._reset_connection()
                # "Conexão indisponível" significa que nada chegou a ser enviado: é seguro refazer.
                if retry and "not available" in str(exc).lower():
                    self.ensure_connection()
                    return self._execute_batch(statements, dictionary, transaction, retry=False)
            raise
        finally:
            try:
                cursor.close()
            except Exception:
                pass
            self._local.db_seconds = getattr(self._local, "db_seconds", 0.0) + time.perf_counter() - started
            self._local.db_trips = getattr(self._local, "db_trips", 0) + 1
        return results

    def _execute_multi(self, cursor, statements, use_transaction):
        parts = [sql for sql, _ in statements]
        params = [value for _, values in statements for value in values]
        if use_transaction:
            parts = ["START TRANSACTION", *parts, "COMMIT"]
        results = []
        try:
            for _ in cursor.execute(";\n".join(parts), tuple(params), multi=True):
                rows = cursor.fetchall() if cursor.with_rows else None
                results.append((rows, cursor.rowcount, cursor.lastrowid))
        except Exception:
            if use_transaction:
                self._rollback_quietly()
            raise
        if use_transaction:
            results = results[1:-1]
        if len(results) != len(statements):
            if use_transaction:
                self._rollback_quietly()
            raise RuntimeError("O banco devolveu uma resposta incompleta ao executar o lote de instruções.")
        return results

    def _execute_sequential(self, cursor, statements, use_transaction):
        results = []
        try:
            if use_transaction:
                self.conn.start_transaction()
            for sql, values in statements:
                cursor.execute(sql, values)
                rows = cursor.fetchall() if cursor.with_rows else None
                results.append((rows, cursor.rowcount, cursor.lastrowid))
            if use_transaction:
                self.conn.commit()
        except Exception:
            if use_transaction:
                self._rollback_quietly()
            raise
        return results

    def _rollback_quietly(self):
        try:
            self.conn.rollback()
        except Exception:
            self._reset_connection()

    @staticmethod
    def _is_connection_error(exc):
        import mysql.connector

        return isinstance(exc, (mysql.connector.errors.InterfaceError, mysql.connector.errors.OperationalError)) or (
            getattr(exc, "errno", None) in {2006, 2013, 2055, 2003}
        )

    def _read_batch(self, statements):
        """Leitura em lote que se recupera sozinha de uma conexão derrubada."""
        try:
            return self._execute_batch(statements, dictionary=True)
        except Exception as exc:
            if not self._is_connection_error(exc):
                raise
            self.ensure_connection()
            return self._execute_batch(statements, dictionary=True)

    def _ensure_daily_backup(self):
        if self._backup_suspended or os.getenv("DISABLE_DAILY_BACKUPS", "").strip().lower() in {"1", "true", "yes"}:
            return
        try:
            backup_service.write_daily_backup(self.list_viagens())
            self.backup_error = None
        except Exception as exc:  # pragma: no cover - depende do ambiente local
            self.backup_error = exc

    def _create_tables(self):
        if not self.conn:
            return

        cursor = self.conn.cursor()
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS viagem (
                id INT NOT NULL AUTO_INCREMENT,
                destino VARCHAR(150) NOT NULL,
                bandeira VARCHAR(12) NULL,
                data_ida DATE NOT NULL,
                data_volta DATE NOT NULL,
                criado_em TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        cursor.execute("SHOW COLUMNS FROM viagem LIKE 'bandeira'")
        if cursor.fetchone() is None:
            cursor.execute("ALTER TABLE viagem ADD COLUMN bandeira VARCHAR(12) NULL AFTER destino")
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS gasto (
                id INT NOT NULL AUTO_INCREMENT,
                viagem_id INT NOT NULL,
                data_gasto DATE NOT NULL,
                descricao VARCHAR(255) NOT NULL,
                categoria VARCHAR(100) NOT NULL,
                moeda VARCHAR(3) NOT NULL DEFAULT 'BRL',
                valor_original DECIMAL(14,2) NOT NULL,
                cotacao DECIMAL(18,8) NOT NULL DEFAULT 1.00000000,
                forma_pagamento VARCHAR(30) NULL,
                observacao TEXT NULL,
                pago BOOLEAN NOT NULL DEFAULT FALSE,
                PRIMARY KEY (id),
                KEY idx_viagem_id (viagem_id),
                KEY idx_gasto_categoria (viagem_id, categoria),
                CONSTRAINT chk_gasto_cotacao
                    CHECK ((moeda = 'BRL' AND cotacao = 1.00000000) OR (moeda <> 'BRL' AND cotacao > 0)),
                CONSTRAINT fk_gasto_viagem
                    FOREIGN KEY (viagem_id) REFERENCES viagem(id)
                    ON DELETE CASCADE
                    ON UPDATE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        cursor.execute("SHOW COLUMNS FROM gasto LIKE 'moeda'")
        currency_column = cursor.fetchone()
        currency_is_enum = currency_column and currency_column[1].lower().startswith("enum(")
        cursor.execute(
            """
            SELECT CHECK_CLAUSE
            FROM information_schema.CHECK_CONSTRAINTS
            WHERE CONSTRAINT_SCHEMA = DATABASE()
              AND CONSTRAINT_NAME = 'chk_gasto_cotacao'
            """
        )
        check_row = cursor.fetchone()
        check_clause = (check_row[0] or "").lower() if check_row else ""
        check_needs_update = not check_row or (
            "clp" in check_clause and "usd" not in check_clause and "eur" not in check_clause
        )
        if currency_is_enum or check_needs_update:
            if check_row:
                cursor.execute("ALTER TABLE gasto DROP CONSTRAINT chk_gasto_cotacao")
            if currency_is_enum:
                cursor.execute("ALTER TABLE gasto MODIFY COLUMN moeda VARCHAR(3) NOT NULL DEFAULT 'BRL'")
            cursor.execute(
                """
                ALTER TABLE gasto
                    ADD CONSTRAINT chk_gasto_cotacao
                    CHECK ((moeda = 'BRL' AND cotacao = 1.00000000) OR (moeda <> 'BRL' AND cotacao > 0))
                """
            )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS planejamento_categoria (
                id INT NOT NULL AUTO_INCREMENT,
                viagem_id INT NOT NULL,
                categoria VARCHAR(100) NOT NULL,
                valor_previsto DECIMAL(14,2) NOT NULL DEFAULT 0.00,
                finalizada BOOLEAN NOT NULL DEFAULT FALSE,
                PRIMARY KEY (id),
                UNIQUE KEY uq_planejamento_viagem_categoria (viagem_id, categoria),
                CONSTRAINT fk_planejamento_viagem
                    FOREIGN KEY (viagem_id) REFERENCES viagem(id)
                    ON DELETE CASCADE
                    ON UPDATE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        cursor.execute("SHOW COLUMNS FROM planejamento_categoria LIKE 'finalizada'")
        if cursor.fetchone() is None:
            cursor.execute("ALTER TABLE planejamento_categoria ADD COLUMN finalizada BOOLEAN NOT NULL DEFAULT FALSE")
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS atividade (
                id INT NOT NULL AUTO_INCREMENT,
                viagem_id INT NOT NULL,
                nome VARCHAR(150) NOT NULL,
                data_atividade DATE NOT NULL,
                horario TIME NULL,
                local VARCHAR(255) NULL,
                custo_estimado DECIMAL(10,2) NULL DEFAULT NULL,
                observacao TEXT NULL,
                situacao VARCHAR(20) NOT NULL DEFAULT 'planejada',
                PRIMARY KEY (id),
                KEY idx_viagem_id (viagem_id),
                CONSTRAINT fk_atividade_viagem
                    FOREIGN KEY (viagem_id) REFERENCES viagem(id)
                    ON DELETE CASCADE
                    ON UPDATE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS reserva (
                id INT NOT NULL AUTO_INCREMENT,
                viagem_id INT NOT NULL,
                tipo VARCHAR(30) NOT NULL,
                fornecedor VARCHAR(150) NOT NULL,
                codigo_confirmacao VARCHAR(150) NULL,
                data_inicio DATE NOT NULL,
                horario_checkin TIME NULL,
                data_fim DATE NOT NULL,
                horario_checkout TIME NULL,
                local VARCHAR(255) NULL,
                prazo_cancelamento DATE NULL,
                situacao VARCHAR(20) NOT NULL DEFAULT 'pendente',
                observacao TEXT NULL,
                PRIMARY KEY (id),
                KEY idx_reserva_viagem_data (viagem_id, data_inicio),
                CONSTRAINT fk_reserva_viagem FOREIGN KEY (viagem_id) REFERENCES viagem(id)
                    ON DELETE CASCADE ON UPDATE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        for column, definition in (
            ("horario_checkin", "TIME NULL AFTER data_inicio"),
            ("horario_checkout", "TIME NULL AFTER data_fim"),
        ):
            cursor.execute("SHOW COLUMNS FROM reserva LIKE %s", (column,))
            if cursor.fetchone() is None:
                cursor.execute(f"ALTER TABLE reserva ADD COLUMN {column} {definition}")
        for table, index in (
            ("gasto", "uq_gasto_id_viagem"),
            ("atividade", "uq_atividade_id_viagem"),
            ("reserva", "uq_reserva_id_viagem"),
        ):
            cursor.execute(f"SHOW INDEX FROM {table} WHERE Key_name = %s", (index,))
            if not cursor.fetchall():
                cursor.execute(f"ALTER TABLE {table} ADD UNIQUE KEY {index} (id, viagem_id)")
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS participante (
                id INT NOT NULL AUTO_INCREMENT,
                viagem_id INT NOT NULL,
                nome VARCHAR(150) NOT NULL,
                PRIMARY KEY (id),
                UNIQUE KEY uq_participante_viagem_nome (viagem_id, nome),
                UNIQUE KEY uq_participante_id_viagem (id, viagem_id),
                CONSTRAINT fk_participante_viagem FOREIGN KEY (viagem_id) REFERENCES viagem(id)
                    ON DELETE CASCADE ON UPDATE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        for constraint in ("fk_pagamento_gasto", "fk_pagamento_participante"):
            self._drop_foreign_key_if_exists(cursor, "pagamento_gasto", constraint)
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS pagamento_gasto (
                id INT NOT NULL AUTO_INCREMENT,
                viagem_id INT NOT NULL,
                gasto_id INT NOT NULL,
                participante_id INT NULL,
                valor_brl DECIMAL(14,2) NOT NULL,
                forma_pagamento VARCHAR(30) NULL,
                PRIMARY KEY (id),
                KEY idx_pagamento_gasto (gasto_id, viagem_id),
                KEY idx_pagamento_participante (participante_id, viagem_id),
                CONSTRAINT chk_pagamento_gasto_valor CHECK (valor_brl > 0)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS anexo (
                id INT NOT NULL AUTO_INCREMENT,
                viagem_id INT NOT NULL,
                gasto_id INT NULL,
                atividade_id INT NULL,
                nome_original VARCHAR(255) NOT NULL,
                nome_armazenado VARCHAR(768) NOT NULL,
                mime_type VARCHAR(80) NOT NULL,
                tamanho_bytes INT UNSIGNED NOT NULL,
                is_capa BOOLEAN NOT NULL DEFAULT FALSE,
                criado_em TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (id),
                UNIQUE KEY uq_anexo_nome_armazenado (nome_armazenado),
                KEY idx_anexo_viagem (viagem_id),
                KEY idx_anexo_gasto (gasto_id, viagem_id),
                KEY idx_anexo_atividade (atividade_id, viagem_id),
                CONSTRAINT fk_anexo_viagem FOREIGN KEY (viagem_id) REFERENCES viagem(id)
                    ON DELETE CASCADE ON UPDATE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
            """
        )
        attachment_foreign_keys = (
            ("fk_anexo_gasto", "gasto_id"),
            ("fk_anexo_atividade", "atividade_id"),
        )
        for constraint, _ in attachment_foreign_keys:
            cursor.execute(
                """
                SELECT COLUMN_NAME
                FROM information_schema.KEY_COLUMN_USAGE
                WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'anexo'
                  AND CONSTRAINT_NAME = %s
                ORDER BY ORDINAL_POSITION
                """,
                (constraint,),
            )
            if cursor.fetchall():
                cursor.execute(f"ALTER TABLE anexo DROP FOREIGN KEY {constraint}")
        cursor.execute("SHOW COLUMNS FROM anexo LIKE 'nome_armazenado'")
        stored_name_column = cursor.fetchone()
        if stored_name_column and stored_name_column[1].lower() != "varchar(768)":
            cursor.execute("ALTER TABLE anexo MODIFY COLUMN nome_armazenado VARCHAR(768) NOT NULL")
        for _, column, index in (
            ("fk_anexo_gasto", "gasto_id", "idx_anexo_gasto"),
            ("fk_anexo_atividade", "atividade_id", "idx_anexo_atividade"),
        ):
            cursor.execute("SHOW INDEX FROM anexo WHERE Key_name = %s", (index,))
            if not cursor.fetchall():
                cursor.execute(f"ALTER TABLE anexo ADD KEY {index} ({column}, viagem_id)")
        cursor.execute("SHOW COLUMNS FROM anexo LIKE 'is_capa'")
        if cursor.fetchone() is None:
            cursor.execute("ALTER TABLE anexo ADD COLUMN is_capa BOOLEAN NOT NULL DEFAULT FALSE AFTER tamanho_bytes")
        cursor.execute("SHOW COLUMNS FROM atividade LIKE 'observacao'")
        if cursor.fetchone() is None:
            cursor.execute("ALTER TABLE atividade ADD COLUMN observacao TEXT NULL AFTER custo_estimado")
        for column, definition in (
            ("horario", "TIME NULL"),
            ("local", "VARCHAR(255) NULL"),
            ("situacao", "VARCHAR(20) NOT NULL DEFAULT 'planejada'"),
        ):
            cursor.execute(f"SHOW COLUMNS FROM atividade LIKE '{column}'")
            if cursor.fetchone() is None:
                cursor.execute(f"ALTER TABLE atividade ADD COLUMN {column} {definition}")
        self.conn.commit()
        cursor.close()

    @staticmethod
    def _drop_foreign_key_if_exists(cursor, table, constraint):
        cursor.execute(
            """
            SELECT COLUMN_NAME
            FROM information_schema.KEY_COLUMN_USAGE
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s
              AND CONSTRAINT_NAME = %s
            ORDER BY ORDINAL_POSITION
            """,
            (table, constraint),
        )
        if cursor.fetchall():
            cursor.execute(f"ALTER TABLE {table} DROP FOREIGN KEY {constraint}")

    def _read_json(self):
        if not DATA_FILE.exists():
            return {"viagem": None}

        try:
            with DATA_FILE.open("r", encoding="utf-8") as arquivo:
                dados = json.load(arquivo)
        except (json.JSONDecodeError, OSError):
            return {"viagem": None}

        if not isinstance(dados, dict):
            return {"viagem": None}

        return dados

    def _write_json(self, dados):
        try:
            with DATA_FILE.open("w", encoding="utf-8") as arquivo:
                json.dump(dados, arquivo, ensure_ascii=False, indent=2)
        except OSError:
            print("Não foi possível salvar os dados no arquivo.")

    def _format_date_to_db(self, value):
        if not value or value == "Não informada":
            return None

        from datetime import datetime

        try:
            return datetime.strptime(value, "%d/%m/%Y").date().isoformat()
        except ValueError:
            return value

    def _parse_date_from_db(self, value):
        if not value:
            return "Não informada"

        from datetime import datetime

        try:
            return datetime.strptime(str(value), "%Y-%m-%d").strftime("%d/%m/%Y")
        except ValueError:
            return str(value)

    def load_data(self):
        if self.mysql_enabled:
            return {"viagens": self.list_viagens()}
        return self._read_json()

    def save_data(self, dados):
        if self.mysql_enabled:
            viagens = dados.get("viagens")
            if viagens is None and dados.get("viagem"):
                viagens = [dados["viagem"]]
            for viagem in viagens or []:
                self.save_viagem(viagem)
            return

        self._ensure_daily_backup()
        self._write_json(dados)
        self._ensure_daily_backup()

    def _json_viagens(self):
        dados = self._read_json()
        viagens = dados.get("viagens")
        if not isinstance(viagens, list):
            viagem = dados.get("viagem")
            viagens = [viagem] if isinstance(viagem, dict) else []

        for viagem_index, viagem in enumerate(viagens, start=1):
            viagem.setdefault("id", viagem_index)
            viagem.setdefault("bandeira", "")
            viagem["bandeira"] = normalize_country_code(viagem["bandeira"], strict=False)
            viagem.setdefault("planejamento", [])
            viagem.setdefault("pessoas", [])
            viagem.setdefault("anexos", [])
            viagem.setdefault("reservas", [])
            people_names = {
                person.get("id"): person.get("nome", "")
                for person in viagem.get("pessoas", [])
            }
            for gasto in viagem.get("gastos", []):
                old_actual = float(gasto.get("valor_real") or 0.0)
                gasto.setdefault("data_gasto", viagem.get("data_ida", "01/01/2000"))
                gasto.setdefault("moeda", "BRL")
                gasto.setdefault("pago", old_actual > 0)
                gasto.setdefault("valor_original", old_actual)
                gasto.setdefault("cotacao", 1.0)
                gasto.setdefault("forma_pagamento", None)
                gasto.setdefault("observacao", "")
                gasto.setdefault("pagamentos", [])
                for payment in gasto["pagamentos"]:
                    payment.setdefault("participante_nome", people_names.get(payment.get("participante_id"), ""))
                    payment.setdefault("forma_pagamento", "")
                    payment["valor_brl"] = float(payment.get("valor_brl", 0))
                gasto["valor_em_brl"] = self._convert_to_brl(gasto["valor_original"], gasto["cotacao"])
            for atividade in viagem.get("atividades", []):
                atividade.setdefault("observacao", "")
                atividade.setdefault("horario", "")
                atividade.setdefault("local", "")
                atividade.setdefault("situacao", "planejada")
            for reserva in viagem.get("reservas", []):
                reserva.setdefault("codigo_confirmacao", "")
                reserva.setdefault("horario_checkin", "")
                reserva.setdefault("horario_checkout", "")
                reserva.setdefault("local", "")
                reserva.setdefault("prazo_cancelamento", "")
                reserva.setdefault("situacao", "pendente")
                reserva.setdefault("observacao", "")
            for attachment in viagem.get("anexos", []):
                attachment.setdefault("is_capa", False)
            viagem.get("atividades", []).sort(
                key=lambda atividade: (
                    datetime.strptime(atividade["data"], "%d/%m/%Y"),
                    atividade.get("horario") or "99:99",
                    atividade.get("nome", "").casefold(),
                )
            )
            for collection in ("gastos", "atividades", "pessoas", "anexos", "reservas"):
                items = viagem.get(collection, [])
                next_item_id = max((int(item.get("id", 0)) for item in items), default=0)
                for item in items:
                    if item.get("id") is None:
                        next_item_id += 1
                        item["id"] = next_item_id
        return viagens

    def list_viagens(self):
        if not self.mysql_enabled:
            return self._json_viagens()

        rows = self._read_batch([("SELECT id FROM viagem ORDER BY data_ida DESC, id DESC", ())])[0][0]
        return [self.get_viagem(row["id"]) for row in rows]

    @_log_if_slow("list_viagem_resumos")
    def list_viagem_resumos(self):
        if not self.mysql_enabled:
            return [
                {
                    "id": viagem["id"],
                    "destino": viagem["destino"],
                    "bandeira": normalize_country_code(viagem.get("bandeira"), strict=False),
                    "data_ida": viagem["data_ida"],
                    "data_volta": viagem["data_volta"],
                }
                for viagem in self._json_viagens()
            ]

        now = time.monotonic()
        with self._cache_lock:
            if CACHE_SECONDS > 0 and self._summary_cache is not None and self._summary_cache_expires > now:
                return deepcopy(self._summary_cache)

        rows = self._read_batch([(
            "SELECT id, destino, bandeira, data_ida, data_volta FROM viagem ORDER BY data_ida DESC, id DESC",
            (),
        )])[0][0]
        result = [
            {
                "id": row["id"],
                "destino": row["destino"],
                "bandeira": normalize_country_code(row.get("bandeira"), strict=False),
                "data_ida": self._parse_date_from_db(row["data_ida"]),
                "data_volta": self._parse_date_from_db(row["data_volta"]),
            }
            for row in rows
        ]
        with self._cache_lock:
            self._summary_cache = deepcopy(result)
            self._summary_cache_expires = time.monotonic() + CACHE_SECONDS
        return result

    def get_viagem(self, viagem_id=None):
        if not self.mysql_enabled:
            viagens = self._json_viagens()
            if viagem_id is not None:
                return next((v for v in viagens if v.get("id") == viagem_id), None)
            return viagens[-1] if viagens else None

        if viagem_id is None:
            rows = self._read_batch([("SELECT id FROM viagem ORDER BY id DESC LIMIT 1", ())])[0][0]
            if not rows:
                return None
            viagem_id = rows[0]["id"]

        cached = self._get_cached_trip(viagem_id)
        if cached is not None:
            return cached
        return self._fetch_trip(viagem_id)

    @_log_if_slow("get_viagem")
    def _fetch_trip(self, viagem_id):
        """Lê a viagem completa com uma única ida ao banco (8 consultas em lote)."""
        results = self._read_batch(self._trip_queries(viagem_id))
        return self._publish_trip(viagem_id, self._build_trip(viagem_id, results))

    @staticmethod
    def _trip_queries(viagem_id):
        params = (viagem_id,)
        return [
            ("SELECT * FROM viagem WHERE id = %s", params),
            ("SELECT * FROM gasto WHERE viagem_id = %s ORDER BY id", params),
            (
                "SELECT * FROM atividade WHERE viagem_id = %s "
                "ORDER BY data_atividade, (horario IS NULL), horario, id",
                params,
            ),
            ("SELECT * FROM reserva WHERE viagem_id = %s ORDER BY data_inicio, id", params),
            ("SELECT id, nome FROM participante WHERE viagem_id = %s ORDER BY nome, id", params),
            (
                "SELECT id, gasto_id, participante_id, valor_brl, forma_pagamento "
                "FROM pagamento_gasto WHERE viagem_id = %s ORDER BY id",
                params,
            ),
            (
                "SELECT id, gasto_id, atividade_id, nome_original, nome_armazenado, mime_type, "
                "tamanho_bytes, is_capa FROM anexo WHERE viagem_id = %s ORDER BY id",
                params,
            ),
            ("SELECT * FROM planejamento_categoria WHERE viagem_id = %s ORDER BY categoria", params),
        ]

    def _publish_trip(self, viagem_id, result):
        """Dá uma versão (`_rev`) à viagem lida e a registra no cache e nos snapshots."""
        if result is None:
            return None
        result["_rev"] = next(self._revisions)
        self._remember_snapshot(viagem_id, result)
        self._set_cached_trip(viagem_id, result)
        return result

    def _build_trip(self, viagem_id, results):
        """Monta o dicionário da viagem a partir do resultado das consultas de `_trip_queries`."""
        viagem_rows, gastos, atividades, reservas, pessoas, pagamentos, anexos, planejamento = (
            rows or [] for rows, _, _ in results
        )
        if not viagem_rows:
            return None
        viagem = viagem_rows[0]
        nomes_por_pessoa = {person["id"]: person["nome"] for person in pessoas}

        pagamentos_por_gasto = {}
        for payment in pagamentos:
            pagamentos_por_gasto.setdefault(payment["gasto_id"], []).append({
                "id": payment["id"],
                "participante_id": payment["participante_id"],
                "participante_nome": nomes_por_pessoa.get(payment["participante_id"], ""),
                "valor_brl": float(payment["valor_brl"]),
                "forma_pagamento": payment["forma_pagamento"] or "",
            })

        result = {
            "id": viagem_id,
            "destino": viagem["destino"],
            "bandeira": normalize_country_code(viagem.get("bandeira"), strict=False),
            "data_ida": self._parse_date_from_db(viagem["data_ida"]),
            "data_volta": self._parse_date_from_db(viagem["data_volta"]),
            "gastos": [
                {
                    "id": gasto["id"],
                    "data_gasto": self._parse_date_from_db(gasto["data_gasto"]),
                    "descricao": gasto["descricao"],
                    "categoria": gasto["categoria"],
                    "moeda": gasto["moeda"],
                    "valor_original": float(gasto["valor_original"]),
                    "cotacao": float(gasto["cotacao"]),
                    "valor_em_brl": self._convert_to_brl(gasto["valor_original"], gasto["cotacao"]),
                    "forma_pagamento": gasto.get("forma_pagamento"),
                    "observacao": gasto.get("observacao") or "",
                    "pago": bool(gasto.get("pago")),
                    "pagamentos": pagamentos_por_gasto.get(gasto["id"], []),
                }
                for gasto in gastos
            ],
            "atividades": [
                {
                    "id": atividade["id"],
                    "nome": atividade["nome"],
                    "data": self._parse_date_from_db(atividade["data_atividade"]),
                    "horario": str(atividade.get("horario") or "")[:5],
                    "local": atividade.get("local") or "",
                    "custo_estimado": float(atividade["custo_estimado"]) if atividade["custo_estimado"] is not None else None,
                    "observacao": atividade.get("observacao") or "",
                    "situacao": atividade.get("situacao") or "planejada",
                }
                for atividade in atividades
            ],
            "reservas": [
                {
                    "id": reserva["id"],
                    "tipo": reserva["tipo"],
                    "fornecedor": reserva["fornecedor"],
                    "codigo_confirmacao": reserva.get("codigo_confirmacao") or "",
                    "data_inicio": self._parse_date_from_db(reserva["data_inicio"]),
                    "horario_checkin": str(reserva.get("horario_checkin") or "")[:5],
                    "data_fim": self._parse_date_from_db(reserva["data_fim"]),
                    "horario_checkout": str(reserva.get("horario_checkout") or "")[:5],
                    "local": reserva.get("local") or "",
                    "prazo_cancelamento": self._parse_date_from_db(reserva["prazo_cancelamento"]) if reserva.get("prazo_cancelamento") else "",
                    "situacao": reserva.get("situacao") or "pendente",
                    "observacao": reserva.get("observacao") or "",
                }
                for reserva in reservas
            ],
            "planejamento": [
                {
                    "id": row["id"],
                    "categoria": row["categoria"],
                    "valor_previsto": float(row["valor_previsto"]),
                    "finalizada": bool(row["finalizada"]),
                }
                for row in planejamento
            ],
            "pessoas": [
                {"id": pessoa["id"], "nome": pessoa["nome"]}
                for pessoa in pessoas
            ],
            "anexos": [dict(anexo) for anexo in anexos],
        }
        return result

    def _convert_to_brl(self, valor_original, cotacao):
        converted = Decimal(str(valor_original)) * Decimal(str(cotacao))
        return float(converted.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

    def _item_spec(self, table):
        """Colunas gravadas e função que extrai, de um item, os valores dessas colunas."""
        if table == "gasto":
            columns = (
                "data_gasto",
                "descricao",
                "categoria",
                "moeda",
                "valor_original",
                "cotacao",
                "forma_pagamento",
                "observacao",
                "pago",
            )
            values_for = lambda item: (
                self._format_date_to_db(item["data_gasto"]),
                item["descricao"],
                item["categoria"],
                item["moeda"],
                float(item["valor_original"]),
                float(item["cotacao"]),
                item.get("forma_pagamento") or None,
                item.get("observacao") or None,
                bool(item.get("pago", False)),
            )
        elif table == "atividade":
            columns = ("nome", "data_atividade", "horario", "local", "custo_estimado", "observacao", "situacao")
            values_for = lambda item: (
                item.get("nome", "Sem nome"),
                self._format_date_to_db(item.get("data", "Não informada")),
                item.get("horario") or None,
                item.get("local") or None,
                float(item["custo_estimado"]) if item.get("custo_estimado") not in (None, "") else None,
                item.get("observacao") or None,
                item.get("situacao") or "planejada",
            )
        elif table == "reserva":
            columns = (
                "tipo", "fornecedor", "codigo_confirmacao", "data_inicio", "horario_checkin",
                "data_fim", "horario_checkout", "local", "prazo_cancelamento", "situacao", "observacao",
            )
            values_for = lambda item: (
                item["tipo"],
                item["fornecedor"],
                item.get("codigo_confirmacao") or None,
                self._format_date_to_db(item["data_inicio"]),
                item.get("horario_checkin") or None,
                self._format_date_to_db(item["data_fim"]),
                item.get("horario_checkout") or None,
                item.get("local") or None,
                self._format_date_to_db(item["prazo_cancelamento"]) if item.get("prazo_cancelamento") else None,
                item.get("situacao") or "pendente",
                item.get("observacao") or None,
            )
        elif table == "planejamento_categoria":
            columns = ("categoria", "valor_previsto", "finalizada")
            values_for = lambda item: (
                item["categoria"],
                float(item.get("valor_previsto", 0.0)),
                bool(item.get("finalizada", False)),
            )
        elif table == "participante":
            columns = ("nome",)
            values_for = lambda item: (item["nome"],)
        else:
            columns = (
                "gasto_id",
                "atividade_id",
                "nome_original",
                "nome_armazenado",
                "mime_type",
                "tamanho_bytes",
                "is_capa",
            )
            values_for = lambda item: (
                item.get("gasto_id"),
                item.get("atividade_id"),
                item.get("nome_original"),
                item.get("nome_armazenado"),
                item.get("mime_type"),
                item.get("tamanho_bytes"),
                bool(item.get("is_capa")),
            )
        return columns, values_for

    def _diff_collection(self, table, new_items, old_items):
        """Compara os itens atuais com o estado conhecido do banco.

        Devolve um dicionário com o que precisa ser atualizado, inserido ou removido;
        itens inalterados não geram nenhuma instrução.
        """
        columns, values_for = self._item_spec(table)
        old_by_id = {item["id"]: item for item in old_items if item.get("id") is not None}
        old_by_category = (
            {str(item["categoria"]).casefold(): item for item in old_items}
            if table == "planejamento_categoria"
            else {}
        )
        retained, updates, inserts = [], [], []
        retained_ids = set()
        for item in new_items:
            old = old_by_id.get(item.get("id"))
            if old is None and old_by_category:
                # Categorias já foram identificadas apenas pelo nome; reaproveita a linha existente.
                old = old_by_category.get(str(item.get("categoria", "")).casefold())
                if old is not None and old["id"] not in retained_ids:
                    item["id"] = old["id"]
                else:
                    old = None
            if old is None or old["id"] in retained_ids:
                inserts.append(item)
                continue
            retained_ids.add(old["id"])
            retained.append(item)
            values = values_for(item)
            if values != values_for(old):
                updates.append((old["id"], values))
        deleted = [item_id for item_id in old_by_id if item_id not in retained_ids]
        return {
            "columns": columns,
            "values_for": values_for,
            "retained": retained,
            "updates": updates,
            "inserts": inserts,
            "deleted": deleted,
        }

    @staticmethod
    def _payment_signature(payments):
        """Forma comparável (sem ids de linha, independente da ordem) dos pagamentos de um gasto."""
        return sorted((key, valor, forma or "") for key, valor, forma in payments)

    def _plan_payments(self, expense, ids_by_name, valid_ids, new_by_name):
        """Resolve os pagadores de um gasto em (referência SQL, parâmetros, valor, forma).

        Valida que cada pagador pertence à viagem. Pagadores identificados só pelo nome e
        ainda não gravados usam a variável de sessão `@p<n>` definida no próprio lote.
        """
        rows = []
        for payment in expense.get("pagamentos") or []:
            participant_id = payment.get("participante_id") or None
            name = (payment.get("participante_nome") or "").strip()
            if participant_id is None and name:
                key = name.casefold()
                if key in ids_by_name:
                    participant_id = ids_by_name[key]
                elif key in new_by_name:
                    rows.append((
                        ("new", new_by_name[key]),
                        f"@p{new_by_name[key]}",
                        (),
                        float(payment["valor_brl"]),
                        payment.get("forma_pagamento") or None,
                    ))
                    continue
                else:
                    raise ValueError(f"O pagador {name} não pertence a esta viagem.")
            if participant_id is not None and participant_id not in valid_ids:
                raise ValueError("O pagador não pertence a esta viagem.")
            rows.append((
                ("id", participant_id or 0),
                "%s" if participant_id is not None else "NULL",
                (participant_id,) if participant_id is not None else (),
                float(payment["valor_brl"]),
                payment.get("forma_pagamento") or None,
            ))
        return rows

    def _plan_trip_changes(self, viagem, baseline, header, created):
        """Monta as instruções SQL mínimas para levar o banco ao estado de `viagem`.

        Retorna (instruções, [(posição da instrução, item inserido)], cabeçalho mudou).
        Todas as validações acontecem aqui, antes de qualquer gravação.
        """
        viagem_id = viagem["id"]
        plans = {
            table: self._diff_collection(table, viagem.get(collection) or [], baseline.get(collection) or [])
            for collection, table in TRIP_COLLECTIONS
        }
        people, expenses, activities = plans["participante"], plans["gasto"], plans["atividade"]

        ids_by_name = {str(person["nome"]).casefold(): person["id"] for person in people["retained"]}
        valid_people_ids = set(ids_by_name.values())
        new_by_name = {str(person["nome"]).casefold(): index for index, person in enumerate(people["inserts"])}
        valid_expense_ids = {item["id"] for item in expenses["retained"]}
        valid_activity_ids = {item["id"] for item in activities["retained"]}

        for attachment in plans["anexo"]["retained"] + plans["anexo"]["inserts"]:
            expense_id = attachment.get("gasto_id")
            activity_id = attachment.get("atividade_id")
            if expense_id is not None and activity_id is not None:
                raise ValueError("Um anexo não pode pertencer a um gasto e a uma atividade ao mesmo tempo.")
            if expense_id is not None and expense_id not in valid_expense_ids:
                raise ValueError("O gasto do anexo não pertence a esta viagem.")
            if activity_id is not None and activity_id not in valid_activity_ids:
                raise ValueError("A atividade do anexo não pertence a esta viagem.")

        old_expenses = {item["id"]: item for item in baseline.get("gastos") or [] if item.get("id") is not None}
        payment_plans = []  # (gasto retido ou novo, índice do novo, pagamentos, havia pagamentos no banco)
        for expense in expenses["retained"]:
            rows = self._plan_payments(expense, ids_by_name, valid_people_ids, new_by_name)
            old_rows = [
                (("id", payment.get("participante_id") or 0), float(payment["valor_brl"]), payment.get("forma_pagamento") or None)
                for payment in old_expenses[expense["id"]].get("pagamentos") or []
            ]
            new_rows = [(key, valor, forma) for key, _, _, valor, forma in rows]
            if self._payment_signature(new_rows) != self._payment_signature(old_rows):
                payment_plans.append((expense, None, rows, bool(old_rows)))
        for index, expense in enumerate(expenses["inserts"]):
            rows = self._plan_payments(expense, ids_by_name, valid_people_ids, new_by_name)
            if rows:
                payment_plans.append((expense, index, rows, False))

        statements = []
        inserts = []

        def add_delete(table, ids):
            if ids:
                placeholders = ", ".join(["%s"] * len(ids))
                statements.append((
                    f"DELETE FROM {table} WHERE viagem_id = %s AND id IN ({placeholders})",
                    (viagem_id, *ids),
                ))

        # 1) Remoções primeiro: liberam nomes únicos que um item novo possa reutilizar.
        add_delete("anexo", plans["anexo"]["deleted"])
        removed_with_payments = [
            item_id for item_id in expenses["deleted"] if old_expenses[item_id].get("pagamentos")
        ]
        if removed_with_payments:
            placeholders = ", ".join(["%s"] * len(removed_with_payments))
            statements.append((
                f"DELETE FROM pagamento_gasto WHERE viagem_id = %s AND gasto_id IN ({placeholders})",
                (viagem_id, *removed_with_payments),
            ))
        for table in ("gasto", "atividade", "reserva", "planejamento_categoria", "participante"):
            add_delete(table, plans[table]["deleted"])

        # 2) Cabeçalho da viagem.
        old_header = (
            baseline.get("destino"),
            baseline.get("bandeira") or None,
            self._format_date_to_db(baseline.get("data_ida")),
            self._format_date_to_db(baseline.get("data_volta")),
        ) if baseline else None
        header_changed = created or header != old_header
        if header_changed and not created:
            statements.append((
                "UPDATE viagem SET destino = %s, bandeira = %s, data_ida = %s, data_volta = %s WHERE id = %s",
                (*header, viagem_id),
            ))

        # 3) Atualizações dos itens alterados.
        for table in ("anexo", "gasto", "atividade", "reserva", "planejamento_categoria", "participante"):
            plan = plans[table]
            assignments = ", ".join(f"{column} = %s" for column in plan["columns"])
            for item_id, values in plan["updates"]:
                statements.append((
                    f"UPDATE {table} SET {assignments} WHERE id = %s AND viagem_id = %s",
                    (*values, item_id, viagem_id),
                ))

        # 4) Inserções. O id gerado é lido do resultado de cada instrução e, quando outros
        #    registros dependem dele (pagadores e pagamentos), guardado numa variável de sessão.
        gasto_vars = {index for _, index, rows, _ in payment_plans if index is not None and rows}
        for table in ("participante", "gasto", "atividade", "reserva", "planejamento_categoria", "anexo"):
            plan = plans[table]
            column_sql = ", ".join(("viagem_id", *plan["columns"]))
            placeholders = ", ".join(["%s"] * (len(plan["columns"]) + 1))
            for index, item in enumerate(plan["inserts"]):
                inserts.append((len(statements), item))
                statements.append((
                    f"INSERT INTO {table} ({column_sql}) VALUES ({placeholders})",
                    (viagem_id, *plan["values_for"](item)),
                ))
                if table == "participante":
                    statements.append((f"SET @p{index} = LAST_INSERT_ID()", ()))
                elif table == "gasto" and index in gasto_vars:
                    statements.append((f"SET @g{index} = LAST_INSERT_ID()", ()))

        # 5) Pagamentos (depois das inserções, pois podem referenciar ids recém-criados).
        for expense, new_index, rows, had_rows in payment_plans:
            if new_index is None:
                gasto_sql, gasto_params = "%s", (expense["id"],)
                if had_rows:
                    statements.append((
                        "DELETE FROM pagamento_gasto WHERE viagem_id = %s AND gasto_id = %s",
                        (viagem_id, expense["id"]),
                    ))
            else:
                gasto_sql, gasto_params = f"@g{new_index}", ()
            for _, participant_sql, participant_params, amount, method in rows:
                statements.append((
                    "INSERT INTO pagamento_gasto (viagem_id, gasto_id, participante_id, valor_brl, forma_pagamento) "
                    f"VALUES (%s, {gasto_sql}, {participant_sql}, %s, %s)",
                    (viagem_id, *gasto_params, *participant_params, amount, method),
                ))
        return statements, inserts, header_changed

    @_log_if_slow("save_viagem")
    def save_viagem(self, viagem):
        if not self.mysql_enabled:
            dados = self._read_json()
            viagens = self._json_viagens()
            self._ensure_daily_backup()
            if viagem.get("id") is None:
                viagem["id"] = max((v["id"] for v in viagens), default=0) + 1
                viagens.append(viagem)
            else:
                for index, existente in enumerate(viagens):
                    if existente.get("id") == viagem["id"]:
                        viagens[index] = viagem
                        break
                else:
                    viagens.append(viagem)
            for collection in ("gastos", "atividades", "pessoas", "anexos", "reservas"):
                items = viagem.setdefault(collection, [])
                next_item_id = max((int(item.get("id", 0)) for item in items), default=0)
                for item in items:
                    if item.get("id") is None:
                        next_item_id += 1
                        item["id"] = next_item_id
            dados.pop("viagem", None)
            dados["viagens"] = viagens
            self._write_json(dados)
            self._ensure_daily_backup()
            self._invalidate_cache(viagem.get("id"))
            return

        self._ensure_daily_backup()
        viagem_id = viagem.get("id")
        created = viagem_id is None
        header = (
            viagem["destino"],
            viagem.get("bandeira") or None,
            self._format_date_to_db(viagem["data_ida"]),
            self._format_date_to_db(viagem["data_volta"]),
        )
        baseline = {}
        if not created:
            baseline = self._baseline_for(viagem)
            if baseline is None:
                raise LookupError("A viagem não foi encontrada no banco de dados.")

        changed = created
        header_changed = created
        results = None
        refresh = False
        statements = []
        try:
            if created:
                results = self._execute_batch([(
                    "INSERT INTO viagem (destino, bandeira, data_ida, data_volta) VALUES (%s, %s, %s, %s)",
                    header,
                )], transaction=True)
                viagem_id = viagem["id"] = results[0][2]
            statements, inserts, header_changed = self._plan_trip_changes(viagem, baseline, header, created)
            if statements:
                changed = True
                # Relê a viagem no mesmo lote (depois das gravações, antes do COMMIT): o cache já
                # sai atualizado e a próxima página não precisa ir ao banco. Em transação externa
                # (restauração de backup) isso é dispensado.
                refresh = self._multi_statements and not getattr(self._local, "external_transaction", False)
                batch = statements + (self._trip_queries(viagem_id) if refresh else [])
                results = self._execute_batch(batch, dictionary=refresh, transaction=True)
                for position, item in inserts:
                    new_id = results[position][2]
                    if not new_id:
                        raise RuntimeError("O banco não informou o id do registro criado.")
                    item["id"] = new_id
        finally:
            if changed:
                self._invalidate_cache(viagem_id, summary=header_changed)
        fresh = self._publish_trip(viagem_id, self._build_trip(viagem_id, results[len(statements):])) if refresh else None
        if fresh is not None:
            # Quem gravou passa a ter como base exatamente o que acabou de ir para o banco.
            viagem["_rev"] = fresh["_rev"]
        elif changed:
            viagem.pop("_rev", None)
        self._ensure_daily_backup()

    def _baseline_for(self, viagem):
        """Estado do banco que serviu de base para `viagem`.

        Usa a cópia exata que foi entregue a quem leu a viagem (identificada por `_rev`),
        o que evita desfazer, por engano, o que outra pessoa gravou no meio tempo. Se essa
        cópia não existir mais, lê o estado atual (cache ou banco).
        """
        revision = viagem.get("_rev")
        if revision is not None:
            with self._cache_lock:
                snapshot = self._snapshots.get(viagem["id"], {}).get(revision)
            if snapshot is not None:
                return snapshot
        return self.get_viagem(viagem["id"])

    @_log_if_slow("restore_viagens")
    def restore_viagens(self, trips, create_backup=True):
        restored = deepcopy(trips)
        for trip in restored:
            trip.pop("id", None)
            for collection in ("gastos", "atividades", "planejamento", "pessoas", "anexos", "reservas"):
                for item in trip.get(collection, []):
                    item.pop("id", None)

        if create_backup:
            self._ensure_daily_backup()
        previous_backup_state = self._backup_suspended
        self._backup_suspended = True
        if self.mysql_enabled:
            self.ensure_connection()
            if self.conn is None:
                self._backup_suspended = previous_backup_state
                raise RuntimeError("Não foi possível estabelecer conexão com o banco de dados.")
            # Todas as viagens entram numa única transação: ou são restauradas por inteiro ou nenhuma.
            self._local.external_transaction = True
            try:
                self.conn.start_transaction()
                for trip in restored:
                    self.save_viagem(trip)
                self.conn.commit()
            except Exception:
                self._rollback_quietly()
                raise
            finally:
                self._local.external_transaction = False
                self._backup_suspended = previous_backup_state
        else:
            previous_data = self._read_json()
            try:
                for trip in restored:
                    self.save_viagem(trip)
            except Exception:
                self._write_json(previous_data)
                raise
            finally:
                self._backup_suspended = previous_backup_state

        if create_backup:
            self._ensure_daily_backup()
        self._invalidate_cache()
        return restored

    @_log_if_slow("delete_viagem")
    def delete_viagem(self, viagem_id):
        self._ensure_daily_backup()
        viagem = self.get_viagem(viagem_id)
        if viagem is None:
            return
        attachment_names = [
            attachment["nome_armazenado"]
            for attachment in viagem.get("anexos", [])
            if attachment.get("nome_armazenado")
        ]
        if not self.mysql_enabled:
            dados = self._read_json()
            viagens = [v for v in self._json_viagens() if v.get("id") != viagem_id]
            dados.pop("viagem", None)
            dados["viagens"] = viagens
            self._write_json(dados)
        else:
            # Filhos apagados de forma explícita, no mesmo lote: não dependem de ON DELETE CASCADE.
            statements = [
                (f"DELETE FROM {table} WHERE viagem_id = %s", (viagem_id,))
                for table in (
                    "anexo", "pagamento_gasto", "gasto", "atividade",
                    "reserva", "planejamento_categoria", "participante",
                )
            ]
            statements.append(("DELETE FROM viagem WHERE id = %s", (viagem_id,)))
            self._execute_batch(statements, transaction=True)
        for stored_name in attachment_names:
            attachment_service.delete_attachment(stored_name)
        self._invalidate_cache(viagem_id, forget=True)
        self._ensure_daily_backup()

    def close(self):
        if self.conn is not None:
            self.conn.close()
            self.conn = None


storage_manager = StorageManager()
