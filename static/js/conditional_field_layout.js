// Moves existing field nodes; field names, controls and condition rules stay intact.
window.createConditionalFieldLayout = function (rows, nameOf, ruleOf, optionsOf) {
  const fields = Array.from(rows);
  const byName = new Map(fields.map((row) => [nameOf(row), row]));
  const placements = fields.map((row) => {
    const rule = ruleOf(row);
    const source = rule && byName.get(rule.field);
    const list = source && optionsOf(source);
    return list ? { row, rule, source, list } : null;
  }).filter(Boolean);
  placements.forEach((placement) => {
    const anchor = document.createComment("conditional-field-position");
    placement.row.before(anchor);
    placement.anchor = anchor;
    placement.source.classList.add("has-conditional-children");
  });

  const expectedOf = (rule, operator) => Object.hasOwn(rule, "value") ? rule.value : rule[operator];
  const optionFor = (list, rule) => {
    const operator = rule.operator || ["equals", "not_equals", "in", "not_in", "contains", "not_contains", "contains_any", "contains_all", "contains_none"].find((key) => Object.hasOwn(rule, key)) || "equals";
    const expected = expectedOf(rule, operator);
    const values = (operator === "in" || operator === "not_in") ? (rule.values ?? expected) : expected;
    const labels = Array.from(list.children).filter((child) => child.matches("label") && child.querySelector(":scope > input"));
    const matching = labels.filter((label) => {
      const input = label.querySelector(":scope > input");
      if (operator === "equals" || operator === "contains") return input.value === expected || (expected === "Tak" && labels.length === 1);
      if (operator === "in" || operator === "contains_any" || operator === "contains_all") return Array.isArray(values) && values.includes(input.value);
      if (operator === "not_equals" || operator === "not_in") return input.checked && (operator === "not_equals" ? input.value !== expected : Array.isArray(values) && !values.includes(input.value));
      return false;
    });
    if (operator === "contains_all") return matching.at(-1) || null;
    return matching.find((label) => label.querySelector(":scope > input").checked) || matching[0] || null;
  };

  return () => {
    // Restore definition order before placing nested and sibling dependencies.
    placements.forEach(({row, anchor}) => anchor.after(row));
    placements.slice().reverse().forEach(({row, rule, list}) => {
      const option = optionFor(list, rule);
      if (option) option.after(row);
    });
  };
};
