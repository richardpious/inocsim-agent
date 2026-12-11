import { useState, useEffect, useRef } from 'react';
import ReactDOM from 'react-dom';
import paramOptions from '../../data/paramOptions.json';
import './ParamValueInput.css';

/**
 * Parameter text input with a portaled preset-options dropdown when `name` exists in `paramOptions`.
 */
export const ParamValueInput = ({ name, value, onChange, onSelect, onBlur, className = 'param-input' }) => {
  const [dropdownPos, setDropdownPos] = useState(null);
  const inputRef = useRef(null);
  const menuRef = useRef(null);
  const options = paramOptions[name];

  useEffect(() => {
    if (!dropdownPos) return;

    const handleClickOutside = (event) => {
      const clickedInput = inputRef.current && inputRef.current.contains(event.target);
      const clickedMenu = menuRef.current && menuRef.current.contains(event.target);
      if (!clickedInput && !clickedMenu) {
        setDropdownPos(null);
      }
    };

    const handleCloseOnScrollOrResize = (event) => {
      if (event.type === 'scroll' && menuRef.current && menuRef.current.contains(event.target)) {
        return;
      }
      setDropdownPos(null);
    };

    document.addEventListener('mousedown', handleClickOutside);
    window.addEventListener('scroll', handleCloseOnScrollOrResize, true);
    window.addEventListener('resize', handleCloseOnScrollOrResize);
    return () => {
      document.removeEventListener('mousedown', handleClickOutside);
      window.removeEventListener('scroll', handleCloseOnScrollOrResize, true);
      window.removeEventListener('resize', handleCloseOnScrollOrResize);
    };
  }, [dropdownPos]);

  const openDropdown = () => {
    if (!options || !inputRef.current) return;
    const rect = inputRef.current.getBoundingClientRect();
    const spaceBelow = window.innerHeight - rect.bottom;
    const openUpward = spaceBelow < 220 && rect.top > 220;
    setDropdownPos({
      top: rect.bottom + 4,
      bottom: window.innerHeight - rect.top + 4,
      left: rect.left,
      width: rect.width,
      openUpward
    });
  };

  return (
    <>
      <input
        ref={inputRef}
        type="text"
        className={className}
        value={value}
        onFocus={openDropdown}
        onClick={openDropdown}
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Escape' || e.key === 'Tab') {
            setDropdownPos(null);
          } else if (e.key === 'Enter') {
            setDropdownPos(null);
            e.currentTarget.blur();
          }
        }}
        onBlur={onBlur}
      />
      {dropdownPos && options && ReactDOM.createPortal(
        <div
          ref={menuRef}
          className="param-options-dropdown"
          style={{
            position: 'fixed',
            left: dropdownPos.left,
            width: dropdownPos.width,
            ...(dropdownPos.openUpward ? { bottom: dropdownPos.bottom } : { top: dropdownPos.top }),
            zIndex: 100000000
          }}
        >
          {options.map(opt => (
            <div
              key={opt}
              className={`param-options-item ${value?.toString() === opt.toString() ? 'selected' : ''}`}
              onMouseDown={(e) => e.preventDefault()}
              onClick={() => {
                onChange(opt);
                setDropdownPos(null);
                if (onSelect) onSelect(opt);
              }}
            >
              {opt}
            </div>
          ))}
        </div>,
        document.body
      )}
    </>
  );
};

export default ParamValueInput;

