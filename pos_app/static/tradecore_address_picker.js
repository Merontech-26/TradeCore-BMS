(function () {
  const root = document.getElementById('businessAddressPicker');
  if (!root) return;
  const region = document.getElementById('address_region');
  const district = document.getElementById('address_district');
  const ward = document.getElementById('address_ward');
  const street = document.getElementById('street_select');
  const manual = document.getElementById('address_street');
  const location = document.getElementById('location');
  const status = document.getElementById('addressStatus');
  let sequence = 0;
  function fill(select, values, selected) {
    const placeholder = select.options[0].cloneNode(true);
    select.replaceChildren(placeholder);
    values.forEach(value => select.add(new Option(value, value)));
    select.value = values.includes(selected) ? selected : '';
    select.disabled = !values.length;
  }
  function sync() {
    location.value = [region.value, district.value, ward.value, manual.value.trim()].filter(Boolean).join(', ');
    location.dispatchEvent(new Event('input', {bubbles:true}));
  }
  async function load(level, restore = {}) {
    const ticket = ++sequence;
    const params = new URLSearchParams({region: region.value, district: district.value, ward: ward.value});
    if (level <= 1) { fill(district, []); fill(ward, []); fill(street, []); }
    if (level <= 2) { fill(ward, []); fill(street, []); }
    if (level <= 3) fill(street, []);
    sync();
    try {
      const response = await fetch(root.dataset.url + '?' + params);
      if (!response.ok) throw new Error('address');
      const data = await response.json();
      if (ticket !== sequence) return;
      if (level === 0) fill(region, data.regions, restore.region);
      if (level <= 1) fill(district, data.districts, restore.district);
      if (level <= 2) fill(ward, data.wards, restore.ward);
      if (level <= 3) fill(street, data.streets, restore.street);
      status.textContent = '';
      if (level === 0 && region.value) return load(1, restore);
      if (level === 1 && district.value) return load(2, restore);
      if (level === 2 && ward.value) return load(3, restore);
      sync();
    } catch (_) {
      if (ticket === sequence) status.textContent = root.dataset.error || 'Unable to load locations. Please retry.';
    }
  }
  region.addEventListener('change', () => { manual.value = ''; load(1); });
  district.addEventListener('change', () => { manual.value = ''; load(2); });
  ward.addEventListener('change', () => { manual.value = ''; load(3); });
  street.addEventListener('change', () => { manual.value = street.value; sync(); });
  manual.addEventListener('input', () => { street.value = [...street.options].some(o => o.value === manual.value) ? manual.value : ''; sync(); });
  load(0, root.dataset);
})();
