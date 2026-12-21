/*
 * Ustawienia wysyłki szablonu formularza: etap i decyzja z aktualnego workflow.
 * Pole decyzji pojawia się tylko wtedy, gdy wybrany etap ma decyzje.
 */
const box = document.querySelector("[data-workflow-mail-trigger]");
if (box) {
  const data = JSON.parse(box.querySelector("[data-trigger-stages]").textContent);
  const automatic = box.querySelector('[name="automatic"]');
  const stage = box.querySelector('[name="trigger_stage"]');
  const decision = box.querySelector('[name="trigger_decision"]');
  let initial = data.decision || "";
  function update() {
    box.querySelector("[data-trigger-stage-field]").hidden = !automatic.checked;
    const decisions = data.stages.find((item) => item.value === stage.value)?.decisions || [];
    const previous = decision.value || initial;
    initial = "";
    decision.replaceChildren(new Option("Bez decyzji — po wejściu na etap", ""));
    decisions.forEach((item) => decision.add(new Option(item.label, item.value)));
    decision.value = decisions.some((item) => item.value === previous) ? previous : "";
    box.querySelector("[data-trigger-decision-field]").hidden = !automatic.checked || decisions.length === 0;
  }
  automatic.addEventListener("change", update);
  stage.addEventListener("change", () => {
    decision.value = "";
    update();
  });
  update();
}
