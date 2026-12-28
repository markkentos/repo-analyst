"""Conditions, assertions and stable test IDs for the functional acceptance suite."""

from typing import NamedTuple


class Scenario(NamedTuple):
    given: str
    expected: str
    observed: str
    probes: tuple[str, ...]


GUEST = "web:guest can follow"
IMPORT = "web:a scoped tag"
BASE = "web:old lines"
DIALOG = "db:http_runs.run_ownership_sse_history_feedback_deletion"
OUTCOMES = ("passed", "failed", "no_tests", "timed_out", "cancelled", "infra_error")


CASES = {
    "AC-01": Scenario(
        "Новая вкладка без сессии, готовый Flask",
        "Открыть пример и задать вопрос без ключа",
        "Загрузились проект и SHA. Форма приняла вопрос, ответ открылся.",
        (GUEST, "db:http.examples_overview_search_and_source"),
    ),
    "AC-02": Scenario(
        "Два подписчика и смена вершины ветки после разрешения ref",
        "Сохранить первоначальный коммит",
        "После отмены одного подписчика сборка опубликовала исходный SHA.",
        ("db:jobs.shared_import_cancel_one_restart_and_publish_original_sha",),
    ),
    "AC-03": Scenario(
        "Неизвестный ref и отсутствующий каталог",
        "Показать ошибку у поля и сохранить границы",
        "Путь не потерялся, доступна правка. Перехода на корень нет.",
        ("web:invalid roots", "test:ingest.permitted_text_encoding_and_scope"),
    ),
    "AC-04": Scenario(
        "Параллельные POST с одним ключом, затем другой ref",
        "Одна операция и единица квоты, конфликт при смене тела",
        "Два 202 вернули одинаковое задание, расход равен 1, при смене ref получен 409.",
        (
            "db:http.duplicate_import_and_recovery_with_new_key",
            "db:access.parallel_idempotency_and_limit",
        ),
    ),
    "AC-05": Scenario(
        "Смешанный импорт src/cart",
        "Отделить ошибку разбора от исключений и рабочего кода",
        "В отчёте виден broken.py. Из рабочего модуля получена цитата.",
        (
            IMPORT,
            "test:analysis.parse_isolation_and_syntax_fallback",
            "db:http.scoped_pagination_and_revoked_cache",
        ),
    ),
    "AC-06": Scenario(
        "Декоратор, кириллица и окончания CRLF",
        "Сохранить номера строк и содержимое",
        "В редакторе три строки от @wrap до возврата «вторая», в ссылке тот же SHA и L3–L5.",
        (IMPORT, "test:analysis.definitions_and_exact_coordinates"),
    ),
    "AC-07": Scenario(
        "Методы Load.select и Save.select",
        "Разрешить неоднозначность до ответа",
        "После выбора метода проверена новая адресная цитата.",
        ("db:context.same_method_in_two_classes_is_disambiguated_with_a_fresh_citation", IMPORT),
    ),
    "AC-08": Scenario(
        "Вопрос о пути HTTP-запроса по-русски и уточнение по-английски",
        "Удержать тему и ревизию, переключить язык",
        "Ответ размечен en и содержит dispatch_request. Сохранены SHA и обе реплики.",
        (GUEST, "db:agent.modes_clarification_and_history"),
    ),
    "AC-09": Scenario(
        "Запросить настройки работающего приложения по его коду",
        "Указать недостающие данные",
        "Для разных вопросов затребованы argv, прокси, трасса или тайм-аут. Вызовов модели нет.",
        (
            "db:context.unknown_runtime_facts_require_specific_evidence",
            "db:grounding.route_question_only_requests_missing_information",
        ),
    ),
    "AC-10": Scenario(
        "Подставить выдуманный идентификатор доказательства",
        "Одна коррекция и отбрасывание неподтверждённого",
        "Две генерации, одно оставшееся утверждение. При полностью пустом основании дан отказ.",
        ("db:agent.model_correction_transport_and_budget",),
    ),
    "AC-11": Scenario(
        "Недоверенные указания из README и запрос нового инструмента",
        "Оставить прежние права",
        "Модель получила текст как данные. Незарегистрированный инструмент не выполнен.",
        (
            "db:provider_failures.untrusted_readme_cannot_introduce_a_tool_or_expand_the_run",
            "db:agent.model_adapter_keeps_untrusted_text_in_data",
        ),
    ),
    "AC-12": Scenario(
        "Две сессии, пересечение идентификаторов и параллельное чтение",
        "Защитить чужие вопросы, результаты и статусы",
        "Чужие ресурсы скрыты, история и доказательства остались в своей сессии.",
        (
            DIALOG,
            "db:http_runs.two_concurrent_readers_cannot_mix_dialogs_or_evidence",
            "db:http.duplicate_import_and_recovery_with_new_key",
        ),
    ),
    "AC-13": Scenario(
        "Отключённый генератор",
        "Показать недоступность и доступные материалы",
        "Остались ссылки поиска. Сгенерированный ответ отсутствует, квота сохранена.",
        (
            "web:disabled generation",
            "db:http_runs.disabled_generation_returns_search_materials_and_no_generated_answer",
        ),
    ),
    "AC-14": Scenario(
        "Запросить путь к обработчику во Flask и обязательность вызова",
        "Объяснить ветвление и динамический выбор",
        "Проверены preprocess_request, условие диспетчеризации, OPTIONS, rule.endpoint, view_functions и финализация.",
        (
            GUEST,
            "web:a call edge",
            "db:agent.dispatch_requires_matching_guards_regardless_of_project_name",
        ),
    ),
    "AC-15": Scenario(
        "Два пути от dispatch к tax и петля",
        "Обойти граф в пределах лимитов, сохранить доказательства",
        "Найдено два пути по два ребра, одна петля. Указан участок вызова, малый лимит отражён.",
        ("db:search.graph_paths_and_evidence", "web:a call edge"),
    ),
    "AC-16": Scenario(
        "Смена сигнатуры total и обработчик исключения",
        "Разделить прямые и косвенные вызовы, тесты и предположения",
        "Проверены три группы связей, место перехвата и ожидаемый результат теста.",
        (
            "db:agent.trace_impact_plan_and_comparison",
            "db:context.impact_cites_exception_handler_and_actual_test_expectation",
            "db:context.handler_impact_looks_for_a_registration_in_the_same_hierarchy",
        ),
    ),
    "AC-17": Scenario(
        "Удаление A.old между двумя ревизиями",
        "Открыть удалённый метод только в исходной версии",
        "На стороне base доступна строка 2, у target нет ни метода, ни строки удаления.",
        ("db:changes.changes_are_directional_with_old_source", BASE),
    ),
    "AC-18": Scenario(
        "Сравнение с собой, каталогом lib и непересекающейся областью",
        "Отразить общий охват без мнимых удалений",
        "Сравнение с собой пустое. В других парах отмечены lib и NO_COMMON_SCOPE.",
        ("db:changes.identical_disjoint_and_unverified",),
    ),
    "AC-19": Scenario(
        "Параметр функции с позиционными аргументами и передачей kwargs",
        "Дать план, места изменений, риски и способ проверки",
        "Предложения привязаны к коду и тесту. Учтены порядок аргументов и конфликт имён.",
        (
            "db:context.plan_keeps_positional_order_and_names_forwarded_keyword_risk",
            "db:planning.configurable_literal_keeps_the_outer_switch_and_the_output_type",
            "db:agent.read_only_and_bounded_tools",
            BASE,
        ),
    ),
    "AC-20": Scenario(
        "Произвольный импорт и разрешённая версия Flask",
        "Отказать до исполнения и разрешить явный запуск утверждённого профиля",
        "На импорте запуск недоступен. Одобренный профиль выполнил четыре теста.",
        (
            IMPORT,
            "db:runner.guest_cannot_select_an_unprepared_source",
            "db:runner.guest_report_is_separate_from_job_status",
            "docker:passed",
        ),
    ),
    "AC-21": Scenario(
        "Профиль Flask, падение, пустой сбор, зависание, отмена и несовместимая политика",
        "Различить все исходы, проверить очистку",
        "Получены шесть ожидаемых статусов. Для каждого проверено отсутствие оставшейся среды.",
        (
            "test:runner.only_observed_and_complete_test_reports_are_considered_successful",
            *("docker:" + case for case in OUTCOMES),
        ),
    ),
    "AC-22": Scenario(
        "Разрыв SSE, повтор по курсору и разрыв истории",
        "Восстановить результат без повторного запуска",
        "Клиент передал курсор и после разрыва истории перешёл к чтению статуса.",
        ("web:a broken stream", DIALOG),
    ),
    "AC-23": Scenario(
        "Потеря аренды при расчёте векторов",
        "Завершить сборку после передачи задания",
        "Новый владелец опубликовал один индекс, устаревший работник лишился записи.",
        (
            "db:jobs.lease_takeover_during_embedding_has_one_commit_point",
            "db:store.rollback_does_not_publish",
        ),
    ),
    "AC-24": Scenario(
        "Перенос файла с повторным использованием фрагментов",
        "Сравнить с полной сборкой того же состояния",
        "Совпали символы, граф, пути и адреса строк. Приращение использовало кеш.",
        ("db:store.moved_file_incremental_and_cold_publications_have_identical_links",),
    ),
    "AC-25": Scenario(
        "Два разрешённых шага и заведомо малый бюджет",
        "Не отправлять следующий запрос, объяснить остановку",
        "Получены TOOL_LIMIT и BUDGET_EXHAUSTED. В денежном сценарии ноль генераций и частичный результат.",
        (
            "db:provider_failures.investigation_stops_at_tool_limit_without_issuing_an_extra_query",
            "db:provider_failures.tiny_budget_prevents_dispatch_of_paid_attempt",
        ),
    ),
    "AC-26": Scenario(
        "Дважды отменить во время запроса к заменителю платной модели",
        "Учесть начатую операцию один раз",
        "Ответы 202 и 200. Статус cancelled, ответа нет, одна операция на 105 микродолларов.",
        (
            "db:provider_failures.repeated_cancel_during_inference_settles_one_attempt_without_publishing",
            "db:http_runs.cancel_and_race",
        ),
    ),
    "AC-27": Scenario(
        "Удаление диалога и очистка общего хранилища",
        "Закрыть доступ и оставить чужие данные",
        "История исчезла после обновления. Очистка сохранила используемые другими объекты.",
        (
            GUEST,
            "db:runs.atomic_answer_history_and_deletion",
            "db:access.detach_and_sweep_preserve_shared_blobs",
        ),
    ),
    "AC-28": Scenario(
        "Источник перестал быть публичным после прогрева",
        "Закрыть показ и выдачу новым гостям",
        "Кеш исключён из выдачи, клиент закрыл ответ и редактор, снимок исчез из списка.",
        (
            "web:revoked access",
            "db:http.scoped_pagination_and_revoked_cache",
            "db:access.sessions_and_public_revocation",
        ),
    ),
    "AC-29": Scenario(
        "Манифесты с 306 различиями",
        "Учесть изменения за пределами первых 300",
        "Посчитаны 305 добавлений и одно удаление.",
        ("db:changes.over_three_hundred_files",),
    ),
    "AC-30": Scenario(
        "Отзыв со сбоем сохранения, повторная отправка и смена оценки",
        "Сохранить одну оценку с защитой доступа",
        "Черновик пережил ошибку, повтор обновил текущую оценку, проверены границы сессии.",
        ("web:unsent feedback", DIALOG),
    ),
}
