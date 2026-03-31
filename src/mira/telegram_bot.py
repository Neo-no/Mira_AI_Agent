from __future__ import annotations

import logging
import os
import queue
import re
import tempfile
import threading
import time
from typing import Any, Dict

import html as html_lib
import markdown2
import telebot
from telebot import types

from .agent import ConsoleAgent
from .audio import audio_acting, audio_processing
from .paths import load_json_file, resolve_credentials_path


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


class TelegramBot:
    def __init__(self, token: str, agent: ConsoleAgent):
        self.bot = telebot.TeleBot(token)
        self.agent = agent
        self.user_sessions: Dict[int, Dict[str, Any]] = {}
        self.message_queue: "queue.Queue[tuple[int, Any]]" = queue.Queue()
        self._register_handlers()

    def _agent_ask(self, prompt: str) -> str:
        try:
            return str(self.agent.send_message(prompt))
        except Exception as exc:
            return f"❌ Ошибка агента: {exc}"

    def _render_markdown_html(self, text: str) -> str:
        try:
            html = markdown2.markdown(text or "", extras=["fenced-code-blocks", "strike", "tables"])
        except Exception:
            html = text or ""

        replacements = (
            ("<strong>", "<b>"), ("</strong>", "</b>"),
            ("<em>", "<i>"), ("</em>", "</i>"),
            ("<h1>", "<b>"), ("</h1>", "</b>\n"),
            ("<h2>", "<b>"), ("</h2>", "</b>\n"),
            ("<h3>", "<b>"), ("</h3>", "</b>\n"),
            ("<p>", ""), ("</p>", "\n\n"),
            ("<ul>", ""), ("</ul>", ""),
            ("<ol>", ""), ("</ol>", ""),
            ("<li>", "• "), ("</li>", "\n"),
        )
        for old, new in replacements:
            html = html.replace(old, new)

        html = re.sub(r"<(?!/?(b|i|u|s|code|pre|a)(\s|>)).*?>", "", html)
        html = re.sub(r"\n{3,}", "\n\n", html)
        return html.strip()

    def _markdown_to_plain(self, text: str) -> str:
        try:
            html = markdown2.markdown(text or "", extras=["fenced-code-blocks", "strike"])
        except Exception:
            html = text or ""
        plain = re.sub(r"<[^>]+>", "", html)
        plain = html_lib.unescape(plain)
        return re.sub(r"\n{3,}", "\n\n", plain).strip()

    def _count_words(self, text: str) -> int:
        return len(text.split())

    def _contains_link(self, text: str) -> bool:
        if not text:
            return False
        pattern = r"(https?://\S+|www\.\S+|\[[^\]]+\]\(https?://[^)]+\))"
        return re.search(pattern, text, re.IGNORECASE) is not None

    def _should_synthesize_speech(self, text: str) -> bool:
        if not text.strip() or self._contains_link(text):
            return False
        return self._count_words(text) <= 50 and len(text) < 1000

    def _send_voice_response(self, chat_id: int, text: str, reply_to_message_id: int | None = None) -> None:
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as temp_file:
                audio_filename = temp_file.name

            tts_text = self._markdown_to_plain(text)
            result_filename = audio_acting(tts_text, audio_filename)

            if os.path.exists(result_filename) and os.path.getsize(result_filename) > 0:
                with open(result_filename, "rb") as audio_file:
                    self.bot.send_voice(
                        chat_id=chat_id,
                        voice=audio_file,
                        reply_to_message_id=reply_to_message_id,
                    )
            else:
                self.bot.send_message(chat_id, text, reply_to_message_id=reply_to_message_id)

            try:
                os.unlink(result_filename)
            except Exception:
                pass
        except Exception as exc:
            logger.error("Ошибка при синтезе речи: %s", exc)

    def _process_voice_message(self, message) -> str:
        try:
            file_info = self.bot.get_file(message.voice.file_id)
            downloaded_file = self.bot.download_file(file_info.file_path)

            with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as temp_file:
                temp_file.write(downloaded_file)
                audio_filename = temp_file.name

            recognized_text = audio_processing(audio_filename)

            try:
                os.unlink(audio_filename)
            except Exception:
                pass

            return recognized_text
        except Exception as exc:
            logger.error("Ошибка при обработке голосового сообщения: %s", exc)
            raise Exception(f"Не удалось распознать голосовое сообщение: {exc}") from exc

    def _register_handlers(self) -> None:
        @self.bot.message_handler(commands=["start", "help"])
        def send_welcome(message):
            user_id = message.from_user.id
            self._initialize_user_session(user_id)
            welcome_text = """
🤖 Добро пожаловать в гости к Мира!

Я могу помочь вам с:
• 💱 Конвертацией валют
• 🌤️ Прогнозом погоды
• ⏰ Текущим временем
• 🛠️ Решением различных задач
• 🎤 Голосовым общением

Доступные команды:
/start - Начать работу
/help - Помощь
/weather - Погода
/currency - Курсы валют
/time - Текущее время
/voice_mode - Переключить голосовой режим
/reset - Сбросить сессию

Просто напишите или наговорите ваш вопрос, и я постараюсь помочь!
            """
            self.bot.reply_to(message, welcome_text)

        @self.bot.message_handler(commands=["voice_mode"])
        def handle_voice_mode(message):
            user_id = message.from_user.id
            self._initialize_user_session(user_id)
            current_mode = self.user_sessions[user_id].get("voice_mode", False)
            self.user_sessions[user_id]["voice_mode"] = not current_mode
            mode_text = "включен" if not current_mode else "выключен"
            self.bot.reply_to(message, f"🎤 Голосовой режим {mode_text}")

        @self.bot.message_handler(commands=["weather"])
        def handle_weather(message):
            user_id = message.from_user.id
            self._initialize_user_session(user_id)
            markup = types.InlineKeyboardMarkup()
            markup.add(types.InlineKeyboardButton("🌤️ Москва", callback_data="weather_moscow"))
            markup.add(types.InlineKeyboardButton("🌤️ Санкт-Петербург", callback_data="weather_spb"))
            markup.add(types.InlineKeyboardButton("🏙️ Другой город", callback_data="weather_other"))
            self.bot.reply_to(
                message,
                "🌤️ *Выберите город для прогноза погоды:*",
                reply_markup=markup,
                parse_mode="Markdown",
            )

        @self.bot.message_handler(commands=["currency"])
        def handle_currency(message):
            user_id = message.from_user.id
            self._initialize_user_session(user_id)
            markup = types.InlineKeyboardMarkup()
            markup.add(types.InlineKeyboardButton("💵 USD → RUB", callback_data="currency_usd_rub"))
            markup.add(types.InlineKeyboardButton("💶 EUR → RUB", callback_data="currency_eur_rub"))
            markup.add(types.InlineKeyboardButton("💷 GBP → RUB", callback_data="currency_gbp_rub"))
            markup.add(types.InlineKeyboardButton("💴 CNY → RUB", callback_data="currency_cny_rub"))
            self.bot.reply_to(
                message,
                "💱 *Выберите пару валют:*",
                reply_markup=markup,
                parse_mode="Markdown",
            )

        @self.bot.message_handler(commands=["time"])
        def handle_time(message):
            user_id = message.from_user.id
            self._initialize_user_session(user_id)
            try:
                response = self._agent_ask("Какое сейчас время?")
                self.bot.reply_to(message, f"⏰ *Текущее время:*\n\n{response}", parse_mode="Markdown")
                if self._should_synthesize_speech(response):
                    self._send_voice_response(message.chat.id, response, message.message_id)
            except Exception as exc:
                logger.error("Time error: %s", exc)
                self.bot.reply_to(message, "❌ Ошибка при получении времени")

        @self.bot.message_handler(commands=["test_voice"])
        def handle_test_voice(message):
            user_id = message.from_user.id
            self._initialize_user_session(user_id)
            test_text = "Привет! Это тестовое голосовое сообщение. Проверка работы озвучки."
            self.bot.reply_to(message, f"🔊 Тестирую озвучку: {test_text}")
            self._send_voice_response(message.chat.id, test_text, message.message_id)

        @self.bot.message_handler(commands=["reset"])
        def handle_reset(message):
            user_id = message.from_user.id
            if user_id in self.user_sessions:
                del self.user_sessions[user_id]
            self.bot.reply_to(message, "🔄 Сессия сброшена. Начните новый диалог.")

        @self.bot.message_handler(content_types=["voice"])
        def handle_voice(message):
            user_id = message.from_user.id
            self._initialize_user_session(user_id)
            try:
                self.bot.send_chat_action(message.chat.id, "typing")
                recognized_text = self._process_voice_message(message)
                self.bot.reply_to(message, f"🎤 *Распознано:* {recognized_text}", parse_mode="Markdown")
                response = self._agent_ask(recognized_text)
                html = self._render_markdown_html(response)
                self.bot.send_message(message.chat.id, f"<b>🤖 Ответ:</b>\n{html}", parse_mode="HTML")
                if self._should_synthesize_speech(response):
                    self._send_voice_response(message.chat.id, response)
                else:
                    self.bot.send_message(message.chat.id, "📝 Ответ слишком длинный для озвучки")
            except Exception as exc:
                logger.error("Voice processing error: %s", exc)
                self.bot.reply_to(message, f"❌ Ошибка при обработке голосового сообщения: {exc}")

        @self.bot.callback_query_handler(func=lambda call: True)
        def handle_callback(call):
            user_id = call.from_user.id
            self._initialize_user_session(user_id)
            if call.data.startswith("weather_"):
                self._handle_weather_callback(call)
            elif call.data.startswith("currency_"):
                self._handle_currency_callback(call)

        @self.bot.message_handler(func=lambda message: True)
        def handle_all_messages(message):
            user_id = message.from_user.id
            self._initialize_user_session(user_id)
            if self.user_sessions[user_id].get("waiting_for_city"):
                self.user_sessions[user_id]["waiting_for_city"] = False
                self._process_weather_request(message, message.text)
                return
            self.message_queue.put((user_id, message))

    def _initialize_user_session(self, user_id: int) -> None:
        if user_id not in self.user_sessions:
            self.user_sessions[user_id] = {
                "waiting_for_city": False,
                "voice_mode": False,
                "message_history": [],
            }

    def _handle_weather_callback(self, call) -> None:
        try:
            if call.data == "weather_moscow":
                self._process_weather_callback(call, "Москва")
            elif call.data == "weather_spb":
                self._process_weather_callback(call, "Санкт-Петербург")
            elif call.data == "weather_other":
                self.bot.edit_message_text(
                    "🌤️ *Введите название города:*",
                    call.message.chat.id,
                    call.message.message_id,
                    parse_mode="Markdown",
                )
                self.user_sessions[call.from_user.id]["waiting_for_city"] = True
        except Exception as exc:
            logger.error("Weather callback error: %s", exc)
            self.bot.answer_callback_query(call.id, "❌ Ошибка при обработке запроса")

    def _process_weather_callback(self, call, city: str) -> None:
        try:
            self.bot.edit_message_text(
                f"⏳ Получаю погоду для {city}...",
                call.message.chat.id,
                call.message.message_id,
            )
            response = self._agent_ask(f"Какая погода в городе {city}?")
            html = self._render_markdown_html(response)
            self.bot.edit_message_text(
                f"<b>🌤️ Погода в {city}:</b>\n\n{html}",
                call.message.chat.id,
                call.message.message_id,
                parse_mode="HTML",
            )
            if self._should_synthesize_speech(response):
                self._send_voice_response(call.message.chat.id, response)
        except Exception as exc:
            logger.error("Weather processing error: %s", exc)
            self.bot.edit_message_text(
                f"❌ Ошибка при получении погоды для {city}",
                call.message.chat.id,
                call.message.message_id,
            )

    def _process_weather_request(self, message, city: str) -> None:
        try:
            self.bot.send_chat_action(message.chat.id, "typing")
            response = self._agent_ask(f"Какая погода в городе {city}?")
            html = self._render_markdown_html(response)
            self.bot.reply_to(message, f"<b>🌤️ Погода в {city}:</b>\n\n{html}", parse_mode="HTML")
            if self._should_synthesize_speech(response):
                self._send_voice_response(message.chat.id, response, message.message_id)
        except Exception as exc:
            logger.error("Weather request error: %s", exc)
            self.bot.reply_to(message, f"❌ Ошибка при получении погоды для {city}")

    def _handle_currency_callback(self, call) -> None:
        try:
            currency_map = {
                "currency_usd_rub": ("USD", "RUB"),
                "currency_eur_rub": ("EUR", "RUB"),
                "currency_gbp_rub": ("GBP", "RUB"),
                "currency_cny_rub": ("CNY", "RUB"),
            }
            from_curr, to_curr = currency_map[call.data]
            self.bot.edit_message_text(
                f"⏳ Получаю курс {from_curr} → {to_curr}...",
                call.message.chat.id,
                call.message.message_id,
            )
            response = self._agent_ask(f"Покажи текущий курс {from_curr} к {to_curr}")
            html = self._render_markdown_html(response)
            self.bot.edit_message_text(
                f"<b>💱 Курс {from_curr} → {to_curr}:</b>\n\n{html}",
                call.message.chat.id,
                call.message.message_id,
                parse_mode="HTML",
            )
            if self._should_synthesize_speech(response):
                self._send_voice_response(call.message.chat.id, response)
        except Exception as exc:
            logger.error("Currency error: %s", exc)
            self.bot.edit_message_text(
                "❌ Ошибка при получении курса валют",
                call.message.chat.id,
                call.message.message_id,
            )

    def _process_agent_requests(self) -> None:
        while True:
            try:
                user_id, message = self.message_queue.get(timeout=1)
                chat_id = message.chat.id
                self.bot.send_chat_action(chat_id, "typing")
                try:
                    response = self._agent_ask(message.text)
                    if len(response) > 4000:
                        parts = [response[i:i + 4000] for i in range(0, len(response), 4000)]
                        for index, part in enumerate(parts):
                            if index == 0:
                                self.bot.reply_to(message, part)
                            else:
                                self.bot.send_message(chat_id, part)
                            time.sleep(0.5)
                    else:
                        html = self._render_markdown_html(response)
                        self.bot.reply_to(message, html, parse_mode="HTML")

                    voice_mode = self.user_sessions[user_id].get("voice_mode", False)
                    if (voice_mode or self._should_synthesize_speech(response)) and not self._contains_link(response) and len(response) <= 500:
                        self._send_voice_response(chat_id, response, message.message_id)
                except Exception as exc:
                    logger.error("Agent error: %s", exc)
                    self.bot.reply_to(message, f"❌ Ошибка при обработке запроса: {exc}")
                self.message_queue.task_done()
            except queue.Empty:
                continue
            except Exception as exc:
                logger.error("Queue processing error: %s", exc)
                time.sleep(1)

    def start_polling(self) -> None:
        logger.info("Starting Telegram bot polling with voice features...")
        processor_thread = threading.Thread(target=self._process_agent_requests, daemon=True)
        processor_thread.start()
        try:
            self.bot.infinity_polling(timeout=60, long_polling_timeout=60)
        except Exception as exc:
            logger.error("Polling error: %s", exc)
            time.sleep(5)
            self.start_polling()


def run_telegram_bot(credentials_path: str | None = None) -> None:
    credentials = load_json_file(resolve_credentials_path(credentials_path))
    agent = ConsoleAgent(credentials_path=credentials_path)

    test_texts = [
        "Тест аудио номер один. Если вы это слышите, синтез речи работает.",
        "Тест аудио номер два. Проверка завершена успешно.",
    ]
    for index, text in enumerate(test_texts, start=1):
        print(f"🔊 Запуск аудио‑теста #{index}...")
        tmp_path = None
        out_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp_file:
                tmp_path = tmp_file.name
            out_path = audio_acting(text, tmp_path)
            if out_path and os.path.exists(out_path) and os.path.getsize(out_path) > 0:
                print(f"✅ Аудио‑тест #{index} выполнен успешно. Файл удалён.")
            else:
                print(f"⚠️ Аудио‑тест #{index}: файл не создан или пустой.")
        except Exception as exc:
            print(f"⚠️ Аудио‑тест #{index} завершился с ошибкой: {exc}")
        finally:
            for path in (out_path, tmp_path):
                try:
                    if path and os.path.exists(path):
                        os.unlink(path)
                except Exception:
                    pass

    telegram_token = credentials.get("telegram_bot_token")
    if not telegram_token:
        raise ValueError(
            "❌ Не найден telegram_bot_token в credentials.json. "
            "Скопируйте config/credentials.example.json в .local/credentials.json и заполните токен."
        )

    bot = TelegramBot(token=telegram_token, agent=agent)
    print("🤖 Бот запускается...")
    while True:
        bot.start_polling()


if __name__ == "__main__":
    run_telegram_bot()
