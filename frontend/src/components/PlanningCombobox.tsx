import { useId, useState } from 'react';

export interface PlanningOption {
  value: string;
  label?: string;
  detail?: string;
}

function matches(text: string, query: string) {
  return text.toLowerCase().replace(/\s+/g, '').includes(query.toLowerCase().replace(/\s+/g, ''));
}

interface Props {
  label: string;
  value: string;
  options: PlanningOption[];
  onChange: (value: string) => void;
  onSelect?: (value: string) => void;
  placeholder?: string;
  maxLength?: number;
  disabled?: boolean;
  selectionOnly?: boolean;
}

export function PlanningCombobox({ label, value, options, onChange, onSelect, placeholder, maxLength, disabled, selectionOnly }: Props) {
  const id = useId();
  const [open, setOpen] = useState(false);
  const [browseAll, setBrowseAll] = useState(false);
  const [highlight, setHighlight] = useState(-1);
  const matching = selectionOnly || browseAll ? options : options.filter((option) =>
    matches(option.value, value) || (option.detail && matches(option.detail, value)),
  );
  const visible = selectionOnly ? matching : matching.slice(0, 40);
  const active = open && !disabled ? visible[highlight] : undefined;
  const expanded = open && !disabled;
  const selectedOption = selectionOnly ? options.find((option) => option.value === value) : undefined;
  const displayValue = selectedOption?.label ?? value;

  function select(option: PlanningOption) {
    onChange(option.value);
    onSelect?.(option.value);
    setOpen(false);
  }

  return (
    <div className="planning-combobox">
      <label className="planning-label" htmlFor={id}>{label}</label>
      <div className="planning-combobox-control">
        <input
          id={id}
          className="planning-control"
          role="combobox"
          aria-autocomplete={selectionOnly ? 'none' : 'list'}
          aria-expanded={expanded}
          aria-controls={expanded ? `${id}-list` : undefined}
          aria-activedescendant={active ? `${id}-option-${highlight}` : undefined}
          value={displayValue}
          maxLength={maxLength}
          placeholder={placeholder}
          disabled={disabled}
          readOnly={selectionOnly}
          autoComplete="off"
          onFocus={() => { setOpen(!selectionOnly); setBrowseAll(false); setHighlight(-1); }}
          onClick={() => {
            if (selectionOnly) {
              setHighlight(-1);
              setOpen(!expanded);
            }
          }}
          onBlur={() => setOpen(false)}
          onChange={(event) => {
            onChange(event.target.value);
            setOpen(true);
            setBrowseAll(false);
            setHighlight(-1);
          }}
          onKeyDown={(event) => {
            if (event.nativeEvent.isComposing) return;
            if (event.key === 'Escape' && expanded) {
              event.preventDefault();
              setOpen(false);
            } else if (event.key === 'Enter' || (selectionOnly && event.key === ' ')) {
              if (!active && !selectionOnly) return;
              event.preventDefault();
              if (active) select(active);
              else setOpen(!expanded);
            } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
              event.preventDefault();
              setOpen(true);
              const last = visible.length - 1;
              const current = expanded ? highlight : -1;
              const next = event.key === 'ArrowDown' ? Math.min(current + 1, last)
                : current <= 0 ? last : current - 1;
              setHighlight(next);
              event.currentTarget.ownerDocument.getElementById(`${id}-option-${next}`)?.scrollIntoView({ block: 'nearest' });
            }
          }}
        />
        <button
          type="button"
          tabIndex={-1}
          aria-label={`Show options for ${label.toLowerCase()}`}
          disabled={disabled}
          onMouseDown={(event) => event.preventDefault()}
          onClick={(event) => {
            event.currentTarget.ownerDocument.getElementById(id)?.focus();
            setOpen(!expanded);
            setBrowseAll(true);
            setHighlight(-1);
          }}
        ><span aria-hidden="true" /></button>
      </div>
      {expanded && (
        <div className="planning-combobox-menu">
          <ul id={`${id}-list`} role="listbox" aria-label={`${label} suggestions`}>
            {visible.map((option, index) => (
              <li key={option.value} id={`${id}-option-${index}`} role="option" aria-selected={index === highlight}
                onMouseDown={(event) => event.preventDefault()} onClick={() => select(option)}>
                <span>{option.label ?? option.value}</span>
                {option.detail && <small>{option.detail}</small>}
              </li>
            ))}
          </ul>
          {visible.length === 0 && <p role="status">No suggestions. You can use what you typed.</p>}
        </div>
      )}
    </div>
  );
}
